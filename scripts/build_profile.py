#!/usr/bin/env python3
"""Build self-hosted profile assets for github.com/NikitaBoyarkin.

Assets generated:
- hero.svg: branded header band — name, role, one-line pitch, animated pixel terminal
- stats.svg: contributions, current/longest streak, public repos, followers (GraphQL)
- activity.svg: 30-day contribution activity sparkline
- metrics.svg: slim self-hosted contribution map (replaces lowlighter/metrics)
- contribution-types.svg: commits / PRs / issues / reviews breakdown
- monthly-activity.svg: contributions aggregated by month
- top-languages.svg: aggregated language bytes donut
- README.md: refresh the 'Last refreshed' marker block

Writes are idempotent: an asset whose content is unchanged apart from the
rendered timestamp is left untouched, so daily runs do not churn git history.

Network calls retry transient GitHub failures (5xx / 429 / timeout) with capped
exponential backoff; a persistent outage is logged and skipped rather than
failing the scheduled refresh. Use --dry-run to preview planned writes without
touching files.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import random
import re
import sys
import textwrap
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from xml.sax.saxutils import escape, unescape

REPO_ROOT = Path(__file__).resolve().parent.parent
# GitHub login is a config value, never the OS user: `$USER` on macOS/Linux is
# the shell account (e.g. "nikitaboarkin"), which would lowercase the rendered
# cards. Prefer an explicit env var, fall back to the profile owner.
DEFAULT_USER = "NikitaBoyarkin"
USER = os.environ.get("GH_USER") or DEFAULT_USER
TOKEN = os.environ.get("GH_TOKEN", "")

DRY_RUN = False


# Rendered timestamps change on every run; ignore them when deciding whether an
# asset actually changed, otherwise each run rewrites every file (CI self-loop).
_TIMESTAMP_RE = re.compile(r"Last updated:[^<\n]*")


def _without_timestamp(content: str) -> str:
    return _TIMESTAMP_RE.sub("Last updated:", content)


def _esc(value: object) -> str:
    """XML-escape a value for both text nodes and single-quoted attributes.

    Language names, the GitHub login and linguist colors come from outside this
    process; raw interpolation produced non-well-formed SVG, and a color carrying
    a quote could escape its attribute.
    """
    return escape(str(value), {'"': "&quot;", "'": "&apos;"})


# Fixed English month labels: strftime("%b") is locale-dependent, so a dev machine
# with LC_TIME=ru_RU rendered Cyrillic months into an otherwise English card.
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def _outlined(content: str, name: str) -> str:
    """Convert card text to paths before the file is compared or written.

    Missing build dependencies must fail loudly here rather than ship a card that
    only looks right on the machine that built it.
    """
    try:
        import svg_text
    except ImportError as exc:  # pragma: no cover - dependency absent on purpose
        raise RuntimeError(
            f"{name}: cannot outline text without fonttools/uharfbuzz ({exc}); "
            "run `uv sync` (see docs/development.md)"
        ) from exc
    return svg_text.outline(content)


def write_asset(path: Path, content: str) -> None:
    """Write an asset file idempotently, respecting --dry-run."""
    if path.suffix == ".svg" and "<text" in content:
        content = _outlined(content, path.name)
    if path.exists() and _without_timestamp(path.read_text(encoding="utf-8")) == _without_timestamp(
        content
    ):
        print(f"Unchanged {path.name} (timestamp-only diff)")
        return
    if path.suffix == ".svg":
        # Fail loudly here rather than commit a card GitHub renders as a broken image.
        # ElementTree parses a root element in *no* namespace without complaint, so
        # this gate once waved through a namespace-less card; assert the document is
        # actually an SVG one, not merely well-formed XML.
        root = ET.fromstring(content)
        if root.tag != f"{{{SVG_NS}}}svg":
            raise ValueError(f"{path.name}: root element is {root.tag!r}, not an SVG document")
    if DRY_RUN:
        print(f"[dry-run] would write {path.name} ({len(content)} chars)")
        return
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, path)
    print(f"Wrote {path.name}")


# Palette — hekcode brand, 60 / 30 / 10:
#   #f8f2da  cream      → background / surfaces
#   #fe4e02  orange     → primary data / actions
#   #1400c3  deep blue  → text / highlights
# Every secondary tone is an opacity on one of these three tokens, never a new
# hex value, so the rendered cards stay exactly 3 colors.
BG = "#f8f2da"
SURFACE = "#f8f2da"
ACCENT = "#fe4e02"
TEXT_MAIN = "#1400c3"
MUTED_OP = "0.62"  # secondary text — blue @62% over cream
FAINT_OP = "0.14"  # gridlines, baselines, empty tracks/tiles — blue @14%
GHOST_OP = "0.45"  # neutral "Other" slice — blue @45%

# GitHub renders a card as an <img>, so the SVG is the only thing that can react to
# the reader's theme. One card therefore ships four files — {light,dark} x
# {desktop,mobile} — and README picks one per media query. The brand stays exactly
# three colours in both themes: the surfaces and the text trade places, the orange
# accent never moves.
#
# Opacities are palette-scoped too: 0.14 of cream over a near-black field is a
# gridline nobody can see, so the dark theme raises it. Values are strings because
# they are interpolated straight into fill-opacity='...'.
PALETTES: dict[str, dict[str, str]] = {
    "light": {
        "bg": "#f8f2da",
        "surface": "#f8f2da",
        "accent": "#fe4e02",
        "text": "#1400c3",
        "muted": "0.62",
        "faint": "0.14",
        "ghost": "0.45",
    },
    "dark": {
        # Deep blue-black rather than GitHub's neutral #0d1117: the card keeps the
        # brand's blue field, so a cream-on-blue profile row does not flash white.
        "bg": "#0b0a1a",
        "surface": "#0b0a1a",
        "accent": "#fe4e02",
        "text": "#f8f2da",
        "muted": "0.72",
        "faint": "0.22",
        "ghost": "0.55",
    },
}

# Layouts share a height with their desktop twin on purpose. README pins one
# `height=` per card; a mobile variant with a different aspect would be letterboxed
# by that attribute, so mobile reflows into the same box instead of growing taller.
DESKTOP = "desktop"
MOBILE = "mobile"

# (filename suffix, palette, layout) for every card, in the order sources are
# declared. First match wins in <picture>, so narrow + dark comes before narrow.
CARD_VARIANTS: tuple[tuple[str, str, str], ...] = (
    ("-mobile-dark", "dark", MOBILE),
    ("-mobile", "light", MOBILE),
    ("-dark", "dark", DESKTOP),
    ("", "light", DESKTOP),
)

# Every card that ships four variants. One list feeds the build, the audit gate and
# the README contract, so a card cannot be half-published: add a stem here and all
# four files, both README sources and the audit check follow.
CARD_STEMS: tuple[str, ...] = (
    "hero",
    "stats",
    "activity",
    "metrics",
    "contribution-types",
    "monthly-activity",
    "top-languages",
    "projects",
)


def card_filenames() -> list[str]:
    """Every generated card file, in <picture> source order per card."""
    return [f"{stem}{suffix}.svg" for stem in CARD_STEMS for suffix, _, _ in CARD_VARIANTS]


def render_card_variants(name: str, build) -> dict[str, str]:
    """Render one card in all four variants: {filename: svg}.

    ``build(layout)`` renders the card; it is called inside the palette context so
    the builders can keep reading the module colour tokens directly. A raise inside
    one variant propagates — a half-published card (light desktop, no dark) is the
    failure this whole layer exists to prevent.
    """
    stem = name.removesuffix(".svg")
    out: dict[str, str] = {}
    for suffix, palette, layout in CARD_VARIANTS:
        with use_palette(palette):
            out[f"{stem}{suffix}.svg"] = build(layout)
    return out


class _UsePalette:
    """Swap the module-level colour tokens for the duration of one card build.

    The builders read BG / TEXT_MAIN / MUTED_OP directly, which keeps sixteen
    f-strings free of a palette argument. Mutating module state is only safe
    because every build goes through this context manager and the previous tokens
    are restored in `finally` — a raise mid-build must not leave the next card dark.
    """

    def __init__(self, name: str) -> None:
        if name not in PALETTES:
            raise ValueError(f"unknown palette {name!r}; expected one of {sorted(PALETTES)}")
        self.name = name
        self._previous: tuple[str, ...] | None = None

    def __enter__(self) -> dict[str, str]:
        global BG, SURFACE, ACCENT, TEXT_MAIN, MUTED_OP, FAINT_OP, GHOST_OP
        self._previous = (BG, SURFACE, ACCENT, TEXT_MAIN, MUTED_OP, FAINT_OP, GHOST_OP)
        spec = PALETTES[self.name]
        BG = spec["bg"]
        SURFACE = spec["surface"]
        ACCENT = spec["accent"]
        TEXT_MAIN = spec["text"]
        MUTED_OP = spec["muted"]
        FAINT_OP = spec["faint"]
        GHOST_OP = spec["ghost"]
        return spec

    def __exit__(self, *exc_info: object) -> None:
        global BG, SURFACE, ACCENT, TEXT_MAIN, MUTED_OP, FAINT_OP, GHOST_OP
        if self._previous is not None:
            BG, SURFACE, ACCENT, TEXT_MAIN, MUTED_OP, FAINT_OP, GHOST_OP = self._previous


def use_palette(name: str) -> _UsePalette:
    """Context manager: render the enclosed card in `name`'s palette."""
    return _UsePalette(name)


# Browsers parse a served .svg as XML: a root element outside this namespace is
# not an SVG document, and the card renders as a broken image whose alt text leaks.
SVG_NS = "http://www.w3.org/2000/svg"


# Hero copy, kept as data so the README header and its test assert the same words.
HERO_NAME = "NIKITA BOYARKIN"
HERO_ROLE = "DATA / PRODUCT ANALYST"
HERO_TAGLINE = (
    "Ambiguous product questions →",
    "clean experiments, SQL pipelines, decisions.",
)
HERO_STRIP = "SQL · Python · Experimentation · CUPED · Retention"

# 3x5 bitmap font for the terminal panel. Each glyph is five rows of three bits
# (bit 2 = leftmost pixel). Rects instead of a webfont keep the panel pixel-crisp
# and let the whole banner stay vector-only.
PIXEL_GLYPHS = {
    " ": (0, 0, 0, 0, 0),
    ",": (0, 0, 0, 2, 4),
    ";": (0, 2, 0, 2, 4),
    "1": (2, 6, 2, 2, 7),
    "B": (6, 5, 6, 5, 6),
    "C": (3, 4, 4, 4, 3),
    "E": (7, 4, 6, 4, 7),
    "F": (7, 4, 6, 4, 4),
    "G": (3, 4, 5, 5, 3),
    "H": (5, 5, 7, 5, 5),
    "I": (7, 2, 2, 2, 7),
    "L": (4, 4, 4, 4, 7),
    "M": (5, 7, 7, 5, 5),
    "N": (5, 7, 7, 7, 5),
    "O": (2, 5, 5, 5, 2),
    "P": (6, 5, 6, 4, 4),
    "R": (6, 5, 6, 5, 5),
    "S": (3, 4, 2, 1, 6),
    "T": (7, 2, 2, 2, 2),
    "U": (5, 5, 5, 5, 7),
    "V": (5, 5, 5, 5, 2),
    "Y": (5, 5, 2, 2, 2),
}

HERO_TERMINAL_LINES = ("SELECT COHORT,", "  RETENTION", "FROM EVENTS", "GROUP BY 1;")

# CSS steps, not smooth easing: the panel has to move in whole pixels. Loaded via
# <img>, so the animation has to live inside the file (GitHub strips page JS).
HERO_TERMINAL_STYLE = """
  <style>
    @keyframes hero-blink{0%,49%{opacity:1}50%,100%{opacity:0}}
    @keyframes hero-load{0%{transform:scaleX(.04)}70%,100%{transform:scaleX(1)}}
    .hero-cursor{animation:hero-blink 1.1s steps(1,end) infinite}
    .hero-bar{transform-origin:516px 160px;animation:hero-load 2.4s steps(10,end) infinite}
    @media (prefers-reduced-motion:reduce){.hero-cursor,.hero-bar{animation:none}}
  </style>"""


def _pixel_text(line: str) -> str:
    """Merge one line of bitmap text into path data, in font units (1 unit = 3 px)."""
    grid = {
        (row, i * 4 + col)
        for i, ch in enumerate(line)
        for row, bits in enumerate(PIXEL_GLYPHS[ch])
        for col in range(3)
        if bits & (1 << (2 - col))
    }
    d: list[str] = []
    done: set[tuple[int, int]] = set()
    for row, x in sorted(grid):
        if (row, x) in done:
            continue
        w = 1
        while (row, x + w) in grid:
            w += 1
        h = 1
        while all((row + h, x + k) in grid for k in range(w)):
            h += 1
        done.update((row + dr, x + k) for dr in range(h) for k in range(w))
        d.append(f"M{x} {row}h{w}v{h}h-{w}")
    return "".join(d)


def build_hero_svg(layout: str = DESKTOP) -> str:
    """Branded header band: name, role, one-line pitch, animated pixel terminal.

    Vector-only and self-hosted. The reference profile opens with an 820x250
    banner that is ~200 KB of base64 GIF; this one carries the same job — name
    and positioning readable before any scroll — in under 4 KB and no raster.

    The right panel is a pixel terminal running a retention query with a blinking
    cursor and a stepped progress bar: the work the profile claims to do, drawn
    rather than asserted. It shows no result number, so the header cannot carry an
    unlinked metric.

    At 360 px the desktop composition is unreadable — a 3x glyph grid scaled to
    phone width is texture, not a query — so the mobile band drops the pixel
    terminal and spends the height on the pitch. The code strip survives as a
    motif: three dots and four bar lines, which is what a terminal looks like at
    that size anyway.
    """
    if layout == MOBILE:
        return _build_hero_mobile()

    W, H = 800, 220
    alt = f"{HERO_NAME} — {HERO_ROLE}. {HERO_TAGLINE[0]} {HERO_TAGLINE[1]}"
    desc = (
        "Header banner: name, role, a one-line positioning statement, and a pixel "
        "terminal panel animating a retention query."
    )
    terminal = "".join(
        f"<path transform='translate(0 {i * 7})' d='{_pixel_text(line)}'/>"
        for i, line in enumerate(HERO_TERMINAL_LINES)
    )
    tagline = "".join(
        f"      <text x='40' y='{146 + i * 22}' fill='{TEXT_MAIN}' fill-opacity='{MUTED_OP}' "
        f"font-family='Segoe UI, Ubuntu, sans-serif' font-size='15px'>{_esc(line)}</text>\n"
        for i, line in enumerate(HERO_TAGLINE)
    )
    svg = f"""\
    <svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 {W} {H}' width='{W}' height='{H}'
         role='img' aria-label='{_esc(alt)}'>
      <title>{_esc(alt)}</title>
      <desc>{_esc(desc)}</desc>{HERO_TERMINAL_STYLE}
      <rect fill='{BG}' width='{W}' height='{H}' rx='8'/>
      <text x='40' y='64' fill='{TEXT_MAIN}' font-family='Segoe UI, Ubuntu, sans-serif'
            font-size='34px' font-weight='800' letter-spacing='1.5'>{_esc(HERO_NAME)}</text>
      <text x='40' y='99' fill='{TEXT_MAIN}' font-family='Segoe UI, Ubuntu, sans-serif'
            font-size='16px' font-weight='700' letter-spacing='2.6'>{_esc(HERO_ROLE)}</text>
      <line x1='40' y1='117' x2='360' y2='117' stroke='{TEXT_MAIN}' stroke-opacity='{FAINT_OP}' stroke-width='1'/>
{tagline}      <text x='40' y='199' fill='{TEXT_MAIN}' fill-opacity='{MUTED_OP}'
            font-family='Segoe UI, Ubuntu, sans-serif' font-size='12px' font-weight='600'>{_esc(HERO_STRIP)}</text>
      <line x1='490' y1='40' x2='490' y2='180' stroke='{TEXT_MAIN}' stroke-opacity='{FAINT_OP}' stroke-width='1'/>
      <rect x='506' y='34' width='258' height='152' fill='none' stroke='{TEXT_MAIN}' stroke-width='2'/>
      <rect x='508' y='36' width='254' height='18' fill='{TEXT_MAIN}' fill-opacity='{FAINT_OP}'/>
      <rect x='516' y='42' width='6' height='6' fill='{ACCENT}'/>
      <rect x='526' y='42' width='6' height='6' fill='{TEXT_MAIN}' fill-opacity='{GHOST_OP}'/>
      <rect x='536' y='42' width='6' height='6' fill='{TEXT_MAIN}' fill-opacity='{GHOST_OP}'/>
      <g transform='translate(516 64) scale(3)' fill='{TEXT_MAIN}'>{terminal}</g>
      <rect class='hero-cursor' x='651' y='127' width='9' height='15' fill='{ACCENT}'/>
      <rect x='516' y='156' width='152' height='8' fill='{TEXT_MAIN}' fill-opacity='{FAINT_OP}'/>
      <rect class='hero-bar' x='516' y='156' width='152' height='8' fill='{ACCENT}'/>
    </svg>
    """
    return textwrap.dedent(svg).strip() + "\n"


def _build_hero_mobile() -> str:
    """360x220 hero: same words, same height, no pixel terminal."""
    W, H = 360, 220
    alt = f"{HERO_NAME} — {HERO_ROLE}. {HERO_TAGLINE[0]} {HERO_TAGLINE[1]}"
    desc = (
        "Header banner: name, role, a one-line positioning statement, and a code "
        "strip standing in for the terminal panel."
    )
    tagline = "".join(
        f"      <text x='16' y='{102 + i * 18}' fill='{TEXT_MAIN}' fill-opacity='{MUTED_OP}' "
        f"font-family='Segoe UI, Ubuntu, sans-serif' font-size='12px'>{_esc(line)}</text>\n"
        for i, line in enumerate(HERO_TAGLINE)
    )
    # Four bar lines of decreasing width: the silhouette of a query without the
    # glyph grid that would only be legible at desktop scale.
    bars = ""
    for i, width in enumerate((150, 196, 118, 92)):
        bars += (
            f"      <rect x='28' y='{176 + i * 11}' width='{width}' height='3' rx='1.5' "
            f"fill='{TEXT_MAIN}' fill-opacity='{FAINT_OP}'/>\n"
        )
    svg = f"""\
    <svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 {W} {H}' width='{W}' height='{H}'
         role='img' aria-label='{_esc(alt)}'>
      <title>{_esc(alt)}</title>
      <desc>{_esc(desc)}</desc>{HERO_TERMINAL_STYLE}
      <rect fill='{BG}' width='{W}' height='{H}' rx='8'/>
      <text x='16' y='40' fill='{TEXT_MAIN}' font-family='Segoe UI, Ubuntu, sans-serif'
            font-size='22px' font-weight='800' letter-spacing='0.6'>{_esc(HERO_NAME)}</text>
      <text x='16' y='62' fill='{TEXT_MAIN}' font-family='Segoe UI, Ubuntu, sans-serif'
            font-size='11px' font-weight='700' letter-spacing='1.6'>{_esc(HERO_ROLE)}</text>
      <line x1='16' y1='74' x2='344' y2='74' stroke='{TEXT_MAIN}' stroke-opacity='{FAINT_OP}' stroke-width='1'/>
{tagline}      <text x='16' y='140' fill='{TEXT_MAIN}' fill-opacity='{MUTED_OP}'
            font-family='Segoe UI, Ubuntu, sans-serif' font-size='11px' font-weight='600'>{_esc(HERO_STRIP)}</text>
      <rect x='16' y='158' width='328' height='50' fill='none' stroke='{TEXT_MAIN}' stroke-opacity='{FAINT_OP}' stroke-width='1'/>
      <rect x='24' y='164' width='6' height='6' fill='{ACCENT}'/>
      <rect x='34' y='164' width='6' height='6' fill='{TEXT_MAIN}' fill-opacity='{GHOST_OP}'/>
      <rect x='44' y='164' width='6' height='6' fill='{TEXT_MAIN}' fill-opacity='{GHOST_OP}'/>
{bars}      <rect class='hero-cursor' x='126' y='198' width='2' height='8' fill='{ACCENT}'/>
    </svg>
    """
    return textwrap.dedent(svg).strip() + "\n"


class GitHubUnavailable(RuntimeError):
    """The GitHub API stayed unreachable (5xx / timeout) after every retry.

    Distinct from a plain ``RuntimeError`` so a caller can treat a transient
    upstream outage differently from a real config error (bad token, bad query).
    """


# HTTP statuses worth retrying: edge/gateway failures and rate limits.
_TRANSIENT_HTTP = frozenset({408, 429, 500, 502, 503, 504})


def graphql(query: str, variables: dict, retries: int = 6) -> dict:
    """POST a GraphQL query, retrying transient GitHub failures with backoff.

    A 5xx / 429 / timeout is transient: the request is retried up to ``retries``
    times with capped exponential backoff plus jitter (honouring ``Retry-After``
    when the API sends it). A 4xx other than 429 is permanent — a bad token or a
    bad query will not heal — so it fails fast. When every attempt is transient,
    ``GitHubUnavailable`` is raised so the caller can tell an upstream outage
    apart from a real config error.
    """
    if not TOKEN:
        raise RuntimeError("GH_TOKEN is not set")
    payload = json.dumps({"query": query, "variables": variables}).encode()
    last_exc: Exception | None = None
    for attempt in range(1, retries + 1):
        req = urllib.request.Request(
            "https://api.github.com/graphql",
            data=payload,
            headers={
                "Authorization": f"bearer {TOKEN}",
                "Content-Type": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                data = json.loads(resp.read().decode())
            if "errors" in data:
                raise RuntimeError("GraphQL errors: " + json.dumps(data["errors"]))
            return data["data"]
        except urllib.error.HTTPError as exc:
            # GitHub reports primary rate limiting as 403, not 429; only that
            # flavour is transient — any other 403 is a bad token and must fail.
            rate_limited = exc.code == 403 and (
                (exc.headers or {}).get("X-RateLimit-Remaining") == "0"
            )
            if exc.code not in _TRANSIENT_HTTP and not rate_limited:
                raise
            last_exc = exc
        except (urllib.error.URLError, TimeoutError) as exc:
            last_exc = exc
        except (json.JSONDecodeError, KeyError) as exc:
            # A 200 carrying an HTML error page or a truncated body: retryable.
            last_exc = exc
        if attempt == retries:
            break
        wait = min(2 ** (attempt - 1), 30)
        headers = getattr(last_exc, "headers", None)
        retry_after = headers.get("Retry-After") if headers else None
        if retry_after and str(retry_after).isdigit():
            wait = max(wait, int(retry_after))
        wait += random.uniform(0, 1)
        print(f"GraphQL attempt {attempt}/{retries} failed: {last_exc}; retrying in {wait:.1f}s")
        time.sleep(wait)
    raise GitHubUnavailable(f"GitHub API unreachable after {retries} attempts: {last_exc}")


def fetch_user_data() -> dict:
    end = datetime.now(timezone.utc).date()
    start = end - timedelta(days=364)
    start = start - timedelta(days=(start.weekday() + 1) % 7)
    query = """
    query($login: String!, $from: DateTime!, $to: DateTime!) {
      user(login: $login) {
        login
        createdAt
        followers {
          totalCount
        }
        repositories(isFork: false, privacy: PUBLIC, first: 100, ownerAffiliations: OWNER) {
          totalCount
          nodes {
            name
          }
        }
        contributionsCollection(from: $from, to: $to) {
          totalCommitContributions
          totalPullRequestContributions
          totalIssueContributions
          totalPullRequestReviewContributions
          contributionCalendar {
            totalContributions
            weeks { contributionDays { date contributionCount } }
          }
        }
      }
    }
    """
    variables = {
        "login": USER,
        "from": start.isoformat() + "T00:00:00Z",
        "to": end.isoformat() + "T23:59:59Z",
    }
    return graphql(query, variables)


def extract_contributions(user_data: dict) -> list[dict]:
    """Flatten the contribution calendar into a list of past days.

    Takes already-fetched user data so a run makes exactly one GraphQL call.
    """
    calendar = user_data["user"]["contributionsCollection"]["contributionCalendar"]
    days = [d for w in calendar["weeks"] for d in w["contributionDays"]]
    today_iso = datetime.now(timezone.utc).date().isoformat()
    return [d for d in days if d["date"] <= today_iso]


def extract_contribution_types(user_data: dict) -> list[tuple[str, int]]:
    """Contribution breakdown by type (commits / PRs / issues / reviews)."""
    c = user_data["user"]["contributionsCollection"]
    return [
        ("Commits", c["totalCommitContributions"]),
        ("Pull Requests", c["totalPullRequestContributions"]),
        ("Issues", c["totalIssueContributions"]),
        ("Code Reviews", c["totalPullRequestReviewContributions"]),
    ]


def extract_repo_stars(user_data: dict) -> dict[str, int]:
    """Public repo star counts, keyed by lowercased repo name.

    A private repo is not in the payload at all — its record resolves to 0 stars
    and sorts with the tail, which is the honest position for a number nobody
    can see.
    """
    repositories = (user_data.get("user") or {}).get("repositories") or {}
    nodes = repositories.get("nodes") or []
    stars: dict[str, int] = {}
    for node in nodes:
        if not isinstance(node, dict) or not node.get("name"):
            continue
        stars[str(node["name"]).lower()] = int(node.get("stargazerCount") or 0)
    return stars


def fetch_repo_stars() -> dict[str, int]:
    """Every public repo's star count, forks included, in one GraphQL call.

    Forks are included on purpose: the catalogue ships at least one (a dashboard
    repo that was forked, then starred) and a fork keeps its own star count, so
    excluding it would drop a 3-star project into the unstarred tail. The
    ``fetch_user_data`` query deliberately keeps ``isFork: false`` because its
    ``totalCount`` feeds the "public repos" stat — a different question.
    """
    query = """
    query($login: String!) {
      user(login: $login) {
        repositories(privacy: PUBLIC, first: 100, ownerAffiliations: OWNER) {
          nodes {
            name
            stargazerCount
          }
        }
      }
    }
    """
    return extract_repo_stars(graphql(query, {"login": USER}))


def compute_streaks(days: list[dict]) -> tuple[int, int, int]:
    total = sum(d["contributionCount"] for d in days)
    current = 0
    for d in reversed(days):
        if d["contributionCount"] > 0:
            current += 1
        else:
            break
    longest = 0
    running = 0
    for d in days:
        if d["contributionCount"] > 0:
            running += 1
            longest = max(longest, running)
        else:
            running = 0
    return total, current, longest


STAT_LABELS = (
    "Contributions",
    "Public Repos",
    "Followers",
    "Current Streak",
    "Longest Streak",
    "Active Since",
)


def build_stats_svg(
    user_data: dict,
    total: int,
    current: int,
    longest: int,
    layout: str = DESKTOP,
) -> str:
    user = user_data["user"]
    public_repos = user["repositories"]["totalCount"]
    followers = user["followers"]["totalCount"]
    # "Active Since" = year the GitHub account was created (user.createdAt),
    # not the year of the first contribution — so it reflects "on GitHub since".
    active_since = datetime.fromisoformat(user["createdAt"].replace("Z", "+00:00")).year

    values = (total, public_repos, followers, current, longest, active_since)

    # Six numbers in one box. Desktop is 3x2 at 495 px; the phone grid is 2x3 in
    # the same 195 px height, with the type pulled down to 22 px so a two-column
    # cell still fits. Nothing is dropped on mobile — the card loses columns, not
    # facts — because these six numbers are the whole point of the card.
    if layout == MOBILE:
        W, H, rx = 360, 195, 6
        cols, cell_w = 2, 180
        row_tops = (54, 98, 142)
        label_fs, value_fs, value_dy = 11, 22, 24
        title_fs, title_y = 14, 26
        footer_fs, footer_y = 11, 186
    else:
        W, H, rx = 495, 195, 4.5
        cols, cell_w = 3, 165
        row_tops = (55, 118)
        label_fs, value_fs, value_dy = 13, 30, 28
        title_fs, title_y = 16, 32
        footer_fs, footer_y = 12, 182

    cells = ""
    for i, (label, value) in enumerate(zip(STAT_LABELS, values)):
        col, row = i % cols, i // cols
        cells += (
            f"        <g transform='translate({col * cell_w}, {row_tops[row]})'>\n"
            f"          <text x='{cell_w / 2}' y='0' text-anchor='middle' fill='{TEXT_MAIN}' "
            f"fill-opacity='{MUTED_OP}' font-family='\"Segoe UI\", Ubuntu, sans-serif' "
            f"font-size='{label_fs}px' font-weight='400'>{label}</text>\n"
            f"          <text x='{cell_w / 2}' y='{value_dy}' text-anchor='middle' fill='{TEXT_MAIN}' "
            f"font-family='\"Segoe UI\", Ubuntu, sans-serif' font-size='{value_fs}px' "
            f"font-weight='700'>{value}</text>\n"
            f"        </g>\n"
        )

    svg = f"""\
    <svg xmlns='http://www.w3.org/2000/svg' style='isolation: isolate' viewBox='0 0 {W} {H}' width='{W}px' height='{H}px'>
      <defs>
        <clipPath id='rs'><rect width='{W}' height='{H}' rx='{rx}'/></clipPath>
      </defs>
      <g clip-path='url(#rs)'>
        <rect fill='{SURFACE}' width='{W}' height='{H}'/>
        <text x='{W / 2}' y='{title_y}' text-anchor='middle' fill='{TEXT_MAIN}' fill-opacity='{MUTED_OP}' font-family='"Segoe UI", Ubuntu, sans-serif' font-size='{title_fs}px' font-weight='400'>{_esc(USER)}'s GitHub Stats</text>
{cells}        <text x='{W / 2}' y='{footer_y}' text-anchor='middle' fill='{TEXT_MAIN}' fill-opacity='{MUTED_OP}' font-family='"Segoe UI", Ubuntu, sans-serif' font-size='{footer_fs}px' font-weight='400'>Last updated: {datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")}</text>
      </g>
    </svg>
    """
    return textwrap.dedent(svg).strip() + "\n"


def build_activity_svg(days: list[dict], layout: str = DESKTOP) -> str:
    tail = days[-30:]
    if layout == MOBILE:
        W, H = 360, 140
        pad_left, pad_right = 16, 16
        pad_top, pad_bottom = 34, 30
        title_fs, title_y, date_fs = 12, 18, 11
    else:
        W, H = 800, 140
        pad_left, pad_right = 40, 20
        pad_top, pad_bottom = 30, 30
        title_fs, title_y, date_fs = 15, 20, 12
    chart_w = W - pad_left - pad_right
    chart_h = H - pad_top - pad_bottom
    n = len(tail)
    max_val = max((d["contributionCount"] for d in tail), default=1)
    if max_val == 0:
        max_val = 1

    points = []
    for i, d in enumerate(tail):
        x = pad_left + (i / (n - 1)) * chart_w if n > 1 else pad_left + chart_w / 2
        y = pad_top + chart_h - (d["contributionCount"] / max_val) * chart_h
        points.append((x, y, d["contributionCount"], d["date"]))

    polyline = " ".join(f"{x:.1f},{y:.1f}" for x, y, _, _ in points)

    circles = ""
    for x, y, count, day in points:
        circles += f"    <circle cx='{x:.1f}' cy='{y:.1f}' r='3' fill='{ACCENT}'><title>{_esc(day)}: {count} contributions</title></circle>\n"

    svg = f"""\
    <svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 {W} {H}' width='{W}px' height='{H}px'>
      <rect fill='{BG}' width='{W}' height='{H}'/>
      <text x='{W / 2}' y='{title_y}' text-anchor='middle' fill='{TEXT_MAIN}' fill-opacity='{MUTED_OP}' font-family='"Segoe UI", Ubuntu, sans-serif' font-size='{title_fs}px' font-weight='400'>Last 30 Days Activity</text>
      <polyline points='{polyline}' fill='none' stroke='{ACCENT}' stroke-width='2' stroke-linecap='round' stroke-linejoin='round' opacity='0.8'/>
    {circles}  <text x='{pad_left}' y='{H - 8}' fill='{TEXT_MAIN}' fill-opacity='{MUTED_OP}' font-family='"Segoe UI", Ubuntu, sans-serif' font-size='{date_fs}px'>{_esc(tail[0]["date"]) if tail else ""}</text>
      <text x='{W - pad_right}' y='{H - 8}' text-anchor='end' fill='{TEXT_MAIN}' fill-opacity='{MUTED_OP}' font-family='"Segoe UI", Ubuntu, sans-serif' font-size='{date_fs}px'>{_esc(tail[-1]["date"]) if tail else ""}</text>
    </svg>
    """
    return textwrap.dedent(svg).strip() + "\n"


def build_contribution_types_svg(items: list[tuple[str, int]], layout: str = DESKTOP) -> str:
    """Horizontal bars: how the year's contributions break down by type."""
    if layout == MOBILE:
        W, H = 360, 195
        label_x, bar_x, bar_w = 16, 104, 196
        label_fs, value_fs, title_fs = 11, 12, 14
    else:
        W, H = 495, 195
        label_x, bar_x, bar_w = 24, 150, 270
        label_fs, value_fs, title_fs = 13, 14, 16
    bar_h = 14
    row_y0, step = 62, 30
    max_val = max((v for _, v in items), default=0) or 1
    rows = ""
    for i, (label, value) in enumerate(items):
        y = row_y0 + i * step
        # A 4 px floor keeps a small non-zero count visible: at 0.0/0.1 px the row
        # renders as an empty track and the card reads as missing data.
        w = max((value / max_val) * bar_w, 4.0) if value else 0.0
        rows += (
            f"    <text x='{label_x}' y='{y + 4}' fill='{TEXT_MAIN}' "
            f"font-family='Segoe UI, Ubuntu, sans-serif' font-size='{label_fs}px'>{_esc(label)}</text>\n"
            f"    <rect x='{bar_x}' y='{y - bar_h + 3}' width='{bar_w}' height='{bar_h}' "
            f"rx='3' fill='{TEXT_MAIN}' fill-opacity='{FAINT_OP}'/>\n"
            f"    <rect x='{bar_x}' y='{y - bar_h + 3}' width='{w:.1f}' height='{bar_h}' "
            f"rx='3' fill='{ACCENT}'><title>{_esc(label)}: {value}</title></rect>\n"
            f"    <text x='{bar_x + bar_w + 10}' y='{y + 4}' fill='{TEXT_MAIN}' "
            f"font-family='Segoe UI, Ubuntu, sans-serif' font-size='{value_fs}px' font-weight='700'>{value}</text>\n"
        )
    svg = f"""\
    <svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 {W} {H}' width='{W}px' height='{H}px'>
      <rect fill='{BG}' width='{W}' height='{H}' rx='6'/>
      <text x='{W / 2}' y='30' text-anchor='middle' fill='{TEXT_MAIN}' fill-opacity='{MUTED_OP}' font-family='Segoe UI, Ubuntu, sans-serif' font-size='{title_fs}px' font-weight='400'>{_esc(USER)}'s Contribution Types</text>
    {rows}  <text x='{W / 2}' y='{H - 10}' text-anchor='middle' fill='{TEXT_MAIN}' fill-opacity='{MUTED_OP}' font-family='Segoe UI, Ubuntu, sans-serif' font-size='11px'>Last updated: {datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")}</text>
    </svg>
    """
    return textwrap.dedent(svg).strip() + "\n"


def build_monthly_activity_svg(days: list[dict], layout: str = DESKTOP) -> str:
    """Vertical bars: contributions aggregated by month (last 12 months).

    Mobile keeps all twelve months but drops the number printed above each bar:
    a three-digit label at a 27 px pitch collides with its neighbour. The values
    stay in the per-bar <title> tooltips, and the annual total is on stats.svg.
    """
    totals: dict[str, int] = {}
    for d in days:
        totals[d["date"][:7]] = totals.get(d["date"][:7], 0) + d["contributionCount"]
    months = sorted(totals)[-12:]
    if layout == MOBILE:
        W, H = 360, 198
        pad_left, pad_right, pad_top, pad_bottom = 12, 12, 58, 40
        title_fs, label_fs = 14, 11
        show_values = False
        # "…(last 12 months)" is 351 px of a 360 px card — it fitted only while the
        # reader's font happened to be narrow. The body already shows twelve months.
        title = f"{USER}'s Monthly Contributions"
    else:
        W, H = 800, 198
        pad_left, pad_right, pad_top, pad_bottom = 60, 20, 58, 40
        title_fs, label_fs = 16, 12
        show_values = True
        title = f"{USER}'s Monthly Contributions (last 12 months)"
    chart_w, chart_h = W - pad_left - pad_right, H - pad_top - pad_bottom
    n = len(months) or 1
    max_val = max((totals[m] for m in months), default=0) or 1
    gap = chart_w / n
    bar_w = gap * 0.6
    bars = ""
    for i, m in enumerate(months):
        value = totals[m]
        h = max((value / max_val) * chart_h, 2.0) if value else 0.0
        x = pad_left + i * gap + (gap - bar_w) / 2
        y = pad_top + chart_h - h
        label = _MONTHS[int(m[5:7]) - 1]
        bars += (
            f"    <rect x='{x:.1f}' y='{y:.1f}' width='{bar_w:.1f}' height='{h:.1f}' rx='2' "
            f"fill='{ACCENT}'><title>{_esc(m)}: {value} contributions</title></rect>\n"
            f"    <text x='{x + bar_w / 2:.1f}' y='{pad_top + chart_h + 16}' text-anchor='middle' "
            f"fill='{TEXT_MAIN}' fill-opacity='{MUTED_OP}' font-family='Segoe UI, Ubuntu, sans-serif' font-size='{label_fs}px'>{label}</text>\n"
        )
        if show_values:
            bars += (
                f"    <text x='{x + bar_w / 2:.1f}' y='{y - 5:.1f}' text-anchor='middle' "
                f"fill='{TEXT_MAIN}' font-family='Segoe UI, Ubuntu, sans-serif' font-size='{label_fs}px'>{value}</text>\n"
            )
    baseline = (
        f"    <line x1='{pad_left}' y1='{pad_top + chart_h}' x2='{W - pad_right}' "
        f"y2='{pad_top + chart_h}' stroke='{TEXT_MAIN}' stroke-opacity='{FAINT_OP}' stroke-width='1'/>\n"
    )
    svg = f"""\
    <svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 {W} {H}' width='{W}px' height='{H}px'>
      <rect fill='{BG}' width='{W}' height='{H}' rx='6'/>
      <text x='{W / 2}' y='28' text-anchor='middle' fill='{TEXT_MAIN}' fill-opacity='{MUTED_OP}' font-family='Segoe UI, Ubuntu, sans-serif' font-size='{title_fs}px' font-weight='400'>{_esc(title)}</text>
    {baseline}{bars}  <text x='{W / 2}' y='{H - 8}' text-anchor='middle' fill='{TEXT_MAIN}' fill-opacity='{MUTED_OP}' font-family='Segoe UI, Ubuntu, sans-serif' font-size='11px'>Last updated: {datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")}</text>
    </svg>
    """
    return textwrap.dedent(svg).strip() + "\n"


def build_metrics_svg(days: list[dict], layout: str = DESKTOP) -> str:
    """Slim self-hosted contribution map — replaces the lowlighter/metrics card.

    A compact year heatmap (~371 cells), small enough to stay well under the
    <=80 KB budget and to render with zero external requests. Headline totals
    live in stats.svg only, so the same numbers are never repeated here.

    Mobile keeps the whole year rather than cropping to a few months: a 53x7 grid
    can only fit 360 px by shrinking the tile, and a dense field of small tiles is
    exactly how GitHub draws its own calendar on a phone. Individual days stop
    being countable at that size, so a less-to-more legend carries the scale.
    """
    if layout == MOBILE:
        # 150 px, not the desktop card's 230: at phone width a 53x7 grid is a
        # 45 px band whether the box is tall or short, and leaving it inside a
        # 230 px card read as a broken render. Unlike stats — whose README <img>
        # pins height="195" — nothing pins this card's height, so it can be the
        # size of its content.
        W, H = 360, 150
        cell, gap = 5.0, 1.4
        pad_left, pad_top = 10, 40
        title_fs, footer_fs = 14, 11
        legend = True
    else:
        W, H = 800, 230
        cell, gap = 11, 3
        pad_left, pad_top = 40, 72
        title_fs, footer_fs = 16, 11
        legend = False
    weeks = [days[i : i + 7] for i in range(0, len(days), 7)]
    max_count = max((d["contributionCount"] for d in days), default=0) or 1
    rects = ""
    for wi, week in enumerate(weeks):
        for di, day in enumerate(week):
            x = pad_left + wi * (cell + gap)
            y = pad_top + di * (cell + gap)
            count = day["contributionCount"]
            # Denser days burn brighter orange; quiet days stay close to the blue
            # field, so the map reads mostly-blue with orange highlights (30 / 60).
            if count > 0:
                fill = f"fill='{ACCENT}' fill-opacity='{0.35 + 0.65 * count / max_count:.2f}'"
            else:
                fill = f"fill='{TEXT_MAIN}' fill-opacity='{FAINT_OP}'"
            rects += (
                f"    <rect x='{x}' y='{y}' width='{cell:g}' height='{cell:g}' rx='{min(2, cell / 2):g}' "
                f"{fill}><title>{_esc(day['date'])}: {count} contributions</title></rect>\n"
            )
    legend_svg = ""
    if legend:
        # Four swatches on the same ramp the tiles use, so the legend cannot drift
        # from the map it explains.
        swatch_y = pad_top + 7 * (cell + gap) + 18
        box = cell * 2
        swatches = ""
        for i, op in enumerate((FAINT_OP, "0.45", "0.75", "1.00")):
            colour = TEXT_MAIN if op == FAINT_OP else ACCENT
            swatches += (
                f"      <rect x='{W - 96 + i * (box + 4):g}' y='{swatch_y:g}' width='{box:g}' "
                f"height='{box:g}' rx='1.5' fill='{colour}' fill-opacity='{op}'/>\n"
            )
        legend_svg = (
            f"      <text x='{W - 104:g}' y='{swatch_y + box / 2 + 4:g}' text-anchor='end' "
            f"fill='{TEXT_MAIN}' fill-opacity='{MUTED_OP}' "
            f"font-family='Segoe UI, Ubuntu, sans-serif' font-size='{footer_fs}px'>Less</text>\n"
            f"{swatches}"
            f"      <text x='{W - 10:g}' y='{swatch_y + box / 2 + 4:g}' text-anchor='end' "
            f"fill='{TEXT_MAIN}' fill-opacity='{MUTED_OP}' "
            f"font-family='Segoe UI, Ubuntu, sans-serif' font-size='{footer_fs}px'>More</text>\n"
        )
    svg = f"""\
    <svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 {W} {H}' width='{W}px' height='{H}px'>
      <rect fill='{BG}' width='{W}' height='{H}' rx='6'/>
      <text x='{W / 2}' y='28' text-anchor='middle' fill='{TEXT_MAIN}' fill-opacity='{MUTED_OP}' font-family='"Segoe UI", Ubuntu, sans-serif' font-size='{title_fs}px' font-weight='400'>{_esc(USER)}'s Contribution Map</text>
    {rects}{legend_svg}  <text x='{W / 2}' y='{H - 10}' text-anchor='middle' fill='{TEXT_MAIN}' fill-opacity='{MUTED_OP}' font-family='"Segoe UI", Ubuntu, sans-serif' font-size='{footer_fs}px'>Last updated: {datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")}</text>
    </svg>
    """
    return textwrap.dedent(svg).strip() + "\n"


def fetch_languages() -> list[tuple[str, int, str]]:
    """Aggregate language bytes across public non-fork repos via GraphQL.

    Returns [(name, bytes, color), ...] sorted by bytes desc. Color is the
    GitHub linguist color for the language (falls back to the cream token).
    """
    query = """
    query($login: String!) {
      user(login: $login) {
        repositories(isFork: false, privacy: PUBLIC, first: 100,
                     ownerAffiliations: OWNER,
                     orderBy: {field: UPDATED_AT, direction: DESC}) {
          nodes {
            languages(first: 50, orderBy: {field: SIZE, direction: DESC}) {
              edges { size node { name color } }
            }
          }
        }
      }
    }
    """
    data = graphql(query, {"login": USER})
    agg: dict[str, list] = {}
    for repo in data["user"]["repositories"]["nodes"]:
        langs = (repo or {}).get("languages")
        if not langs:
            continue
        for edge in langs["edges"]:
            name = edge["node"]["name"]
            color = edge["node"].get("color") or TEXT_MAIN
            size = edge["size"]
            agg.setdefault(name, [0, color])[0] += size
    items = [(name, v[0], v[1]) for name, v in agg.items()]
    # Name is the tie-break so equal byte counts keep a stable order; the repo
    # order from the API is UPDATED_AT, which changes between runs.
    items.sort(key=lambda x: (-x[1], x[0]))
    return items


def _truncate(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "\u2026"


def _clamp_note(text: str, limit: int) -> str:
    """Shorten a quoted result at a clause boundary, never mid-word.

    A card that ends ``…calibrated by simulati…`` reads as a rendering bug: the
    line is a quotation from the case study, so it should stop where a clause
    stops. Falls back to the last word boundary and an ellipsis.
    """
    if len(text) <= limit:
        return text
    head = text[:limit]
    for marker in ("; ", ". ", " — "):
        cut = head.rfind(marker)
        if cut >= limit // 2:
            if marker == " — ":
                return head[:cut].rstrip(" ,;—-")
            return head[: cut + 1]
    cut = head.rfind(" ")
    return (head[:cut] if cut > 0 else head).rstrip(" ,;—-") + "\u2026"


def build_top_languages_svg(langs: list[tuple[str, int, str]], layout: str = DESKTOP) -> str:
    import math

    if layout == MOBILE:
        W, H = 360, 258
        cx, cy, R, sw = 71, 132, 45, 14
        legend_x, label_x, pct_x = 128, 144, 348
        name_fs, pct_fs, title_fs = 11, 11, 14
        legend_y0, legend_step = 62, 19
        swatch, center_fs, center_pct_fs = 10, 12, 11
        center_limit = 9
    else:
        W, H = 460, 258
        cx, cy, R, sw = 104, 132, 60, 19
        legend_x, label_x, pct_x = 196, 215, W - 18
        name_fs, pct_fs, title_fs = 13, 13, 16
        legend_y0, legend_step = 56, 19
        swatch, center_fs, center_pct_fs = 12, 14, 13
        center_limit = 11
    circumference = 2 * math.pi * R
    total = sum(s for _, s, _ in langs) or 1

    # Fold everything past the top 8 into a single "Other" slice so the legend
    # stays readable and the card height is fixed. Language brand colors are
    # semantic (kept); "Other" is a neutral cream token.
    rows = [(n, s, c, 1.0) for n, s, c in langs[:8]]
    if len(langs) > 8:
        rows.append(("Other", sum(s for _, s, _ in langs[8:]), TEXT_MAIN, GHOST_OP))

    gap = 1.5 if len(rows) > 1 else 0.0
    cum = 0.0
    slices = ""
    for name, size, color, alpha in rows:
        frac = size / total
        dash = max(frac * circumference - gap, 0.5)
        offset = -cum * circumference
        slices += (
            f"    <circle cx='{cx}' cy='{cy}' r='{R}' fill='none' stroke='{_esc(color)}' "
            f"stroke-opacity='{alpha}' "
            f"stroke-width='{sw}' stroke-dasharray='{dash:.1f} {circumference - dash:.1f}' "
            f"stroke-dashoffset='{offset:.1f}'>"
            f"<title>{_esc(name)}: {size / total * 100:.1f}%</title></circle>\n"
        )
        cum += frac

    legend = ""
    for i, (name, size, color, alpha) in enumerate(rows):
        ly = legend_y0 + i * legend_step
        pct = size / total * 100
        legend += (
            f"    <rect x='{legend_x}' y='{ly - swatch + 2}' width='{swatch}' height='{swatch}' rx='2' fill='{_esc(color)}' "
            f"fill-opacity='{alpha}' "
            f"stroke='{TEXT_MAIN}' stroke-opacity='0.25' stroke-width='0.5'/>\n"
            f"    <text x='{label_x}' y='{ly}' fill='{TEXT_MAIN}' "
            f"font-family='Segoe UI, Ubuntu, sans-serif' font-size='{name_fs}px'>{_esc(name)}</text>\n"
            f"    <text x='{pct_x}' y='{ly}' text-anchor='end' fill='{TEXT_MAIN}' fill-opacity='{MUTED_OP}' "
            f"font-family='Segoe UI, Ubuntu, sans-serif' font-size='{pct_fs}px'>{pct:.1f}%</text>\n"
        )

    center = ""
    if rows:
        center = (
            f"    <text x='{cx}' y='{cy - 4}' text-anchor='middle' fill='{TEXT_MAIN}' "
            f"font-family='Segoe UI, Ubuntu, sans-serif' font-size='{center_fs}px' "
            f"font-weight='700'>{_esc(_truncate(rows[0][0], center_limit))}</text>\n"
            f"    <text x='{cx}' y='{cy + 15}' text-anchor='middle' fill='{TEXT_MAIN}' "
            f"font-family='Segoe UI, Ubuntu, sans-serif' font-size='{center_pct_fs}px' "
            f"font-weight='700'>{rows[0][1] / total * 100:.0f}%</text>\n"
        )

    svg = f"""\
    <svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 {W} {H}' width='{W}px' height='{H}px'>
      <rect fill='{BG}' width='{W}' height='{H}' rx='6'/>
      <text x='{W / 2}' y='30' text-anchor='middle' fill='{TEXT_MAIN}' fill-opacity='{MUTED_OP}'
            font-family='Segoe UI, Ubuntu, sans-serif' font-size='{title_fs}px' font-weight='400'>{_esc(USER)}'s Top Languages</text>
      <g transform='rotate(-90 {cx} {cy})'>
        <circle cx='{cx}' cy='{cy}' r='{R}' fill='none' stroke='{TEXT_MAIN}' stroke-opacity='{FAINT_OP}' stroke-width='{sw}'/>
    {slices}  </g>
    {center}{legend}    <text x='{W / 2}' y='{H - 10}' text-anchor='middle' fill='{TEXT_MAIN}' fill-opacity='{MUTED_OP}'
            font-family='Segoe UI, Ubuntu, sans-serif' font-size='11px'>Last updated: {datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")}</text>
    </svg>
    """
    return textwrap.dedent(svg).strip() + "\n"


_NOTES_BLOCK_RE = re.compile(
    r"(<!-- RECENT-POSTS-LIST:START -->)(.*?)(<!-- RECENT-POSTS-LIST:END -->)",
    re.DOTALL,
)

NOTES_FEED_URL = "https://nikitaboyarkin.github.io/rss.xml"
NOTES_LIMIT = 5
NOTES_UTM = "utm_source=github&utm_medium=profile_readme&utm_campaign=notes"
NOTES_TOPIC_BADGE = "https://img.shields.io/badge/{label}-{color}?style=flat-square"
NOTES_TOPIC_COLOR = "6e7681"
# Colours the site already uses for the same words, so a badge never invents a hue.
NOTES_TOPIC_COLORS = {
    "decision-log": "fe4e02",
    "guide": "0f2a2b",
    "framework": "0f2a2b",
    "note": "6e7681",
}


def _topic_badge(topic: str) -> str:
    """Static shields badge for a note's subject; shields needs '-' doubled."""
    label = topic.replace("-", "--").replace("_", "__").replace(" ", "_")
    color = NOTES_TOPIC_COLORS.get(topic, NOTES_TOPIC_COLOR)
    return NOTES_TOPIC_BADGE.format(label=label, color=color)


def parse_notes(xml_text: str) -> list[tuple[str, str, datetime, str]]:
    """RSS feed → newest-first (title, link, published, topic).

    The first <category> is the post's subject (decision-log, guide, …); the rest
    are free-form tags. An item missing a field is skipped rather than half-rendered.
    """
    root = ET.fromstring(xml_text)
    notes = []
    for item in root.iter("item"):
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        raw = (item.findtext("pubDate") or "").strip()
        category = item.find("category")
        topic = (category.text or "").strip() if category is not None else ""
        if title and link and raw and topic:
            notes.append((title, link, parsedate_to_datetime(raw), topic))
    return sorted(notes, key=lambda note: note[2], reverse=True)


def fetch_notes(
    url: str = NOTES_FEED_URL, retries: int = 3
) -> list[tuple[str, str, datetime, str]]:
    """GET the site RSS, retrying transient failures like the registry fetch does."""
    last_exc: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "build_profile"})
            with urllib.request.urlopen(req, timeout=60) as resp:
                return parse_notes(resp.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, OSError, ET.ParseError) as exc:
            last_exc = exc
            if attempt == retries:
                break
            time.sleep(2 ** (attempt - 1))
    raise RuntimeError(f"could not fetch notes feed: {last_exc}")


def render_notes_table(content: str, notes: list[tuple[str, str, datetime, str]] | None) -> str:
    """Render the Recent-Notes block as a two-column table: note link, subject badge.

    No notes (fetch failed) leaves the block untouched rather than emptying it. The
    table header sits inside the markers, so header and rows must come from the same
    renderer: anything written inside the markers is replaced wholesale.
    """
    if not notes:
        return content
    rows = []
    for title, link, _published, topic in notes[:NOTES_LIMIT]:
        url = link if "utm_source=" in link else f"{link}{'&' if '?' in link else '?'}{NOTES_UTM}"
        safe_title = title.replace("|", r"\|")
        rows.append(f"| [{safe_title}]({url}) | ![{topic}]({_topic_badge(topic)}) |")
    body = "\n".join(["| Заметка | Тема |", "| --- | --- |", *rows])
    block = f"<!-- RECENT-POSTS-LIST:START -->\n{body}\n<!-- RECENT-POSTS-LIST:END -->"
    return _NOTES_BLOCK_RE.sub(lambda _: block, content)


# Project registry — the portfolio site publishes every project as JSON, and the
# profile renders that same registry so the README and the site can never disagree
# about which projects exist. The site owns the list; this only formats it.
PROJECTS_REGISTRY_URL = (
    "https://raw.githubusercontent.com/NikitaBoyarkin/"
    "NikitaBoyarkin.github.io/master/public/projects.json"
)

PROJECTS_SVG_NAME = "projects.svg"
PROJECTS_SVG_URL = (
    "https://raw.githubusercontent.com/NikitaBoyarkin/NikitaBoyarkin/main/projects.svg"
)

ALL_PROJECTS_START = "<!-- ALL-PROJECTS:START -->"
ALL_PROJECTS_END = "<!-- ALL-PROJECTS:END -->"

# Site tracks rendered in this order; unknown tracks are ignored, not guessed.
TRACK_ORDER = ("experiments", "analytics", "product", "engineering")

# ASCII-only labels: emoji are dropped because a screen reader reads them verbatim
# ("test tube Experiments"), and the vector card has no emoji font. The README rows
# use the same plain words, so one track name serves both surfaces.
TRACK_PLAIN_LABELS = {
    "experiments": "Experiments",
    "analytics": "Analytics",
    "product": "Product",
    "engineering": "Engineering",
}

# Volta sub-cases are ordered by depth, not by track: the four core cases carry the
# product argument, and each later layer adds a reading (extended, market jobs, the
# v2 segmentation, causal validation). The label is the card's eyebrow, so a reader
# scrolling the appendix knows how far from the core a case sits.
LAYER_PLAIN_LABELS = {
    "core": "Core",
    "extended": "Extended",
    "market-jobs": "Market jobs",
    "rat-v2": "RAT v2",
    "causal": "Causal",
}

# The catalogue is tiered, not flat. Six cases carry the profile's strongest
# evidence and render as full cards; everything else folds into per-track card
# grids under a <details>. A wall of 31 equal-weight cards
# made the flagship indistinguishable from the tail, and 31 covers plus ~230
# shields badges is a slow page that nobody scans. The order here is the order a
# recruiter should meet the work: flagship, SQL, experiments, product, breadth.
FEATURED_SLUGS = (
    "volta",
    "sql",
    "ab",
    "product-ab-funnel",
    "supabase",
    "oss-catalog",
)
FEATURED_LIMIT = len(FEATURED_SLUGS)
INDEX_RESULT_CHARS = 190

# Authored headline for the Volta appendix, the same numbers the flagship case
# study defends. Kept out of the registry on purpose: these are the profile's
# claim about one product, not a field every project has.
VOLTA_HEADLINE = "+5.72 pp KYC conversion · €208.5K A/B impact · €282K LTV"


def fetch_projects_registry(url: str = PROJECTS_REGISTRY_URL, retries: int = 3) -> dict:
    """GET the project registry JSON, retrying transient network failures.

    Mirrors the ``graphql()`` backoff idiom. Any failure — network, non-200, or
    malformed JSON — surfaces as ``RuntimeError`` so the caller can leave the
    README untouched instead of shipping a half-rendered block.
    """
    last_exc: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "build_profile"})
            with urllib.request.urlopen(req, timeout=60) as resp:
                status = getattr(resp, "status", 200)
                if status != 200:
                    raise RuntimeError(f"registry returned HTTP {status}")
                return json.loads(resp.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            last_exc = exc
            if attempt == retries:
                break
            wait = 2 ** (attempt - 1)
            print(f"registry attempt {attempt}/{retries} failed: {exc}; retrying in {wait}s")
            time.sleep(wait)
    raise RuntimeError(f"could not fetch projects registry: {last_exc}")


def load_projects_registry(source: str = PROJECTS_REGISTRY_URL) -> dict:
    """Read the registry from a local path when it exists, else fetch it as a URL."""
    path = Path(source)
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return fetch_projects_registry(source)


def _clean_text(value: object) -> str:
    """Collapse runs of whitespace/newlines so a description stays one markdown line."""
    return " ".join(str(value or "").split())


def _pick(record: dict, en_key: str, ru_key: str) -> str:
    """Prefer the EN field, fall back to the RU one.

    The site registry is bilingual (`title`/`title_en`, `description`/`description_en`);
    the profile renders EN to match the rest of the README. The fallback keeps an
    older RU-only registry rendering instead of producing empty bullets.
    """
    return _clean_text(record.get(en_key)) or _clean_text(record.get(ru_key))


# UTM scheme — docs/development.md §UTM scheme. `<section>` is utm_campaign and
# the project slug travels as utm_content, so one campaign covers the whole
# catalogue while individual projects stay separable in PostHog.
UTM_SOURCE = "github"
UTM_MEDIUM = "profile_readme"
SITE_HOST = "nikitaboyarkin.github.io"


def _utm_slug(value: object) -> str:
    """Registry slug → utm_content: lower, ASCII, underscore-joined."""
    return re.sub(r"[^a-z0-9]+", "_", _clean_text(value).lower()).strip("_")


def _utm(url: str, campaign: str, content: object = "") -> str:
    """Tag a portfolio-site link with the profile UTM scheme.

    Only the site host is tagged: repo links (github.com) and the raw asset
    host are other domains where a utm_* is noise, and a link that already
    carries a campaign is left alone so the scheme is not applied twice.
    A `#fragment` stays last.
    """
    if not url or SITE_HOST not in url or "utm_campaign=" in url:
        return url
    base, _, fragment = url.partition("#")
    params = [
        f"utm_source={UTM_SOURCE}",
        f"utm_medium={UTM_MEDIUM}",
        f"utm_campaign={campaign}",
    ]
    slug = _utm_slug(content)
    if slug:
        params.append(f"utm_content={slug}")
    joiner = "&" if "?" in base else "?"
    tagged = f"{base}{joiner}{'&'.join(params)}"
    return f"{tagged}#{fragment}" if fragment else tagged


# Tools are a stack signal for a screener, not a manifest: past four the card's
# stack row wraps under the action badges and stops being scannable.
TOOL_LIMIT = 4

# Registry tool names are free text ("pandas / NumPy", "uv + ruff", "Docker /
# Fly.io"), so a badge is matched by the first alias contained in the name.
# Ordered longest-first: "postgres" must win over "sql", "scikit-learn" over
# anything shorter. A tool with no Simple Icons mark still gets a badge — the
# label carries the meaning, the missing logo is not an error.
TOOL_ICONS = (
    ("scikit-learn", "scikitlearn", "F7931E"),
    ("google sheets", "googlesheets", "34A853"),
    ("statsmodels", "scipy", "8CAAE6"),
    ("matplotlib", "matplotlib", "11557C"),
    ("seaborn", "matplotlib", "11557C"),
    ("supabase", "supabase", "3FCF8E"),
    ("postgres", "postgresql", "4169E1"),
    ("jupyter", "jupyter", "F37626"),
    ("playwright", "playwright", "2EAD33"),
    ("bootstrap", "bootstrap", "7952B3"),
    ("tableau", "tableau", "E97627"),
    ("superset", "apachesuperset", "20A6C9"),
    ("streamlit", "streamlit", "FF4B4B"),
    ("typescript", "typescript", "3178C6"),
    ("javascript", "javascript", "F7DF1E"),
    ("tailwind", "tailwindcss", "06B6D4"),
    ("lightgbm", "scikitlearn", "F7931E"),
    ("pyspark", "apachespark", "E25A1C"),
    ("airflow", "apacheairflow", "017CEE"),
    ("posthog", "posthog", "000000"),
    ("fastapi", "fastapi", "009688"),
    ("pandas", "pandas", "150458"),
    ("openpyxl", "microsoftexcel", "217346"),
    ("obsidian", "obsidian", "7C3AED"),
    ("markdown", "markdown", "000000"),
    ("pyyaml", "yaml", "CB171E"),
    ("sqlite", "sqlite", "003B57"),
    ("duckdb", "duckdb", "FFF000"),
    ("numpy", "numpy", "013243"),
    ("scipy", "scipy", "8CAAE6"),
    ("docker", "docker", "2496ED"),
    ("pytest", "pytest", "0A9EDC"),
    ("quartz", "obsidian", "7C3AED"),
    ("aiogram", "telegram", "26A5E4"),
    ("python", "python", "3776AB"),
    ("astro", "astro", "BC52EE"),
    ("plotly", "plotly", "3F4F75"),
    ("sql", "postgresql", "4169E1"),
    ("css", "css", "663399"),
    ("mdx", "mdx", "1B1F24"),
    ("svg", "svg", "FFB13B"),
    ("dbt", "dbt", "FF694A"),
    ("ruff", "python", "3776AB"),
    ("mypy", "python", "3776AB"),
    ("uv", "python", "3776AB"),
    ("fly", "flydotio", "24175B"),
    ("d3", "d3", "F9A03C"),
)

TOOL_BADGE = "https://img.shields.io/badge/{label}-{color}?style=flat-square{logo}"
TOOL_LOGO = "&logo={slug}&logoColor=white"


# Featured cards. Each opens on the site's own cover art —
# `public/images/<slug>.svg` in the portfolio repo, a 1200×600 titled diagram —
# so the README and the portfolio show the same picture of a project. Volta
# sub-cases have no art of their own and render in the text index instead.
#
# The map is explicit rather than `f"{slug}.svg"` on purpose: a project added to
# the registry before its cover exists must render without an image, not with an
# <img> that 404s.
COVER_BASE = f"https://{SITE_HOST}/images/"
COVER_BY_SLUG = {
    "ab": "ab.svg",
    "airflow": "airflow.svg",
    "bot": "bot.svg",
    "causal": "causal.svg",
    "churn": "churn.svg",
    "clickhouse": "clickhouse.svg",
    "cohort": "cohort.svg",
    "crm-experiment-lab": "crm-experiment-lab.svg",
    "delivery": "delivery.svg",
    "games": "games.svg",
    "garden": "garden.svg",
    "gmv-drop-rca": "gmv-drop-rca.svg",
    "linkedin": "linkedin.svg",
    "marketplace-liquidity": "marketplace-liquidity.svg",
    "ml": "ml.svg",
    "mm-program-page": "mm-program-page.svg",
    "oss-catalog": "oss-catalog.svg",
    "posthog": "posthog.svg",
    "product-ab-funnel": "product-ab-funnel.svg",
    "promo": "promo.svg",
    "python": "python.svg",
    "rag": "rag.svg",
    "rfm": "rfm.svg",
    "sales-calls": "sales-calls.svg",
    "scrolly": "scrolly.svg",
    "serp-rank": "serp-rank.svg",
    "site": "site.svg",
    "sql": "sql.svg",
    "streamlit": "streamlit.svg",
    "supabase": "supabase.svg",
    "volta": "volta.svg",
}
# The vector default is the rule; a cover that ships as a raster has to be
# declared here on purpose. Only a test reads this.
COVER_RASTERS = frozenset()

# One card is one table cell. Constant because the tests and the padding cell
# must agree with the renderer on the exact opening tag.
CARD_CELL_OPEN = '<td width="50%" valign="top">'
CARD_CELL_EMPTY = f"{CARD_CELL_OPEN}</td>"


def _cover_url(record: dict) -> str:
    """Public cover image for one project, or "" when it has no registered cover."""
    slug = _clean_text(record.get("slug"))
    name = COVER_BY_SLUG.get(slug)
    if not name:
        return ""
    return COVER_BASE + urllib.parse.quote(name)


def _demo_url(record: dict) -> str:
    """Absolute URL of the live demo, or "" when the project ships none.

    The registry stores a site-hosted demo relative to the site
    (`demos/ab/index.html`); the two demos that live elsewhere carry an absolute
    URL already.
    """
    demo = _clean_text(record.get("demo"))
    if not demo:
        return ""
    if demo.startswith(("http://", "https://")):
        return demo
    return f"https://{SITE_HOST}/" + demo.lstrip("/")


# Badge URLs. Rendered as raw `<img>` inside the card's `<td>` — a markdown badge
# would print as literal brackets there. The star counter is shields' live
# endpoint rather than a number baked in here: it changes between page views, so a
# snapshot would be wrong by the next day.
#
# `flat-square` rather than `for-the-badge`: four button-weight badges overflow a
# half-width column and wrap "Case study" onto a line of its own. The counter also
# drops its "stars" label — the GitHub mark plus a number reads as a count on its
# own, and the 36 px it frees keeps a long repo name on the same line. Orange is
# spent once, on the case study (the primary action) and the counter; repo and demo
# are ink, so the row reads as one call to action instead of two competing ones.
REPO_BADGE = (
    "https://img.shields.io/badge/Repo-{name}-0f2a2b?style=flat-square&logo=github&logoColor=fe4e02"
)
DEMO_BADGE = "https://img.shields.io/badge/Demo-0f2a2b?style=flat-square&logo=github"
CASE_STUDY_BADGE = "https://img.shields.io/badge/Case_study-fe4e02?style=flat-square"
PRIVATE_BADGE = "https://img.shields.io/badge/repo-private-6e7681?style=flat-square"
STARS_BADGE = (
    "https://img.shields.io/github/stars/{path}?style=flat-square&label=&logo=github&color=fe4e02"
)


def _badge_escape(value: str) -> str:
    """shields.io static-badge escaping: '-' → '--', '_' → '__', ' ' → '_'."""
    return value.replace("-", "--").replace("_", "__").replace(" ", "_")


def _badge(url: str, alt: str) -> str:
    """One shields badge as HTML. The URL is attribute-escaped (`&` → `&amp;`)."""
    return f'<img src="{_esc(url)}" alt="{_esc(alt)}" />'


def _linked_badge(href: str, url: str, alt: str) -> str:
    return f'<a href="{_esc(href)}">{_badge(url, alt)}</a>'


def _repo_name(record: dict) -> str:
    """Last path segment of the github URL — the Repo badge label."""
    github = _clean_text(record.get("github")).rstrip("/")
    return github.rsplit("/", 1)[-1] if github else ""


def _stars_badge(record: dict) -> str:
    """Linked live star-count badge for a public repo, or "" when unparsable.

    The owner/repo pair is read from the registry's github URL (``GitHub`` casing
    matters to shields), so the badge follows a rename in the registry instead of
    repeating an owner hardcoded here.
    """
    github = _clean_text(record.get("github")).rstrip("/")
    path = urllib.parse.urlsplit(github).path.strip("/")
    if path.count("/") != 1:
        return ""
    return _linked_badge(github, STARS_BADGE.format(path=path), f"Stars for {path}")


def _project_stars(record: dict, stars: dict[str, int] | None) -> int:
    """Star count of the record's repo, 0 when unknown.

    ``stars`` is keyed by lowercased repo name (``extract_repo_stars``); the
    registry's github URL is the link between the two. A private or renamed repo
    simply has no entry and lands in the zero-star tail.
    """
    if not stars:
        return 0
    github = _clean_text(record.get("github")).rstrip("/")
    name = urllib.parse.urlsplit(github).path.strip("/").rsplit("/", 1)[-1]
    return stars.get(name.lower(), 0)


def _tool_badge(tool: str) -> str:
    """One flat-square stack badge: brand icon + the tool name as the label.

    Unknown tools keep the label and drop the logo, so a registry addition
    renders without editing the alias table.
    """
    needle = tool.lower()
    slug, color = "", "6E7681"
    for alias, icon_slug, icon_color in TOOL_ICONS:
        if alias in needle:
            slug, color = icon_slug, icon_color
            break
    # "Supabase (Postgres + RLS + Edge Functions)" as a badge label is a
    # paragraph; the icon carries the identity, the head of the name is enough.
    shown = tool.split(" (")[0] if len(tool) > 24 else tool
    label = urllib.parse.quote(_badge_escape(shown), safe="")
    logo = TOOL_LOGO.format(slug=slug) if slug else ""
    return _badge(TOOL_BADGE.format(label=label, color=color, logo=logo), shown)


def _card_badges(record: dict, campaign: str = "featured") -> str:
    """The card's action row: repo · stars · demo · case study.

    Raw `<a>`/`<img>`, not markdown: GitHub does not run the markdown parser
    inside an HTML table cell, so `[![Repo](…)](…)` would print as literal
    brackets. The star count is shields' live endpoint, so a number that changes
    between page views needs no rebuild here.

    A private repo is not linked — its URL 404s for an anonymous reader — and gets
    a "repo private" badge instead of a dead button.
    """
    href = _utm(_clean_text(record.get("href")), campaign, record.get("slug"))
    demo = _utm(_demo_url(record), campaign, record.get("slug"))
    github = _clean_text(record.get("github")).rstrip("/")
    private = bool(record.get("private"))
    badges: list[str] = []
    if github and not private:
        name = _repo_name(record)
        badges.append(
            _linked_badge(github, REPO_BADGE.format(name=_badge_escape(name)), f"Repo: {name}")
        )
        stars = _stars_badge(record)
        if stars:
            badges.append(stars)
    if demo:
        badges.append(_linked_badge(demo, DEMO_BADGE, "Live demo"))
    if href:
        badges.append(_linked_badge(href, CASE_STUDY_BADGE, "Case study"))
    if private:
        badges.append(_badge(PRIVATE_BADGE, "Private repository"))
    return " ".join(badges)


def _card_cell(
    record: dict,
    cover: str,
    eyebrow: str,
    campaign: str = "featured",
) -> list[str]:
    """One card cell: cover (optional), eyebrow, title, badges, stack.

    Only the featured tier uses this now; the rest of the catalogue is grouped
    card grids. ``campaign`` keeps the section's UTM bucket
    (docs/development.md §UTM scheme).

    Cards carry no prose line: the covers, titles, badges and stack are the
    directory entry, and the registry's result sentence lives in the collapsed
    indexes and llms.txt instead.

    The title is text, not the cream wordmark used as a heading before: a heading a
    screen reader can read beats a branded chip, and the cover above it already
    carries the brand. The cover is the click target, so the title stays a plain
    heading instead of a third link to the same case study. It is an `<h3>` rather
    than the nesting-correct `<h4>` on purpose: nothing consumes a profile README's
    outline, and GitHub renders `<h4>` at body size, which would erase the card's
    only hierarchy cue.
    """
    title = _pick(record, "title_en", "title")
    href = _utm(_clean_text(record.get("href")), campaign, record.get("slug"))
    tools = [_clean_text(tool) for tool in record.get("tools") or [] if _clean_text(tool)]

    cell = [CARD_CELL_OPEN]
    # An untitled record must not become an empty heading, and a cover link with an
    # empty alt is a link with no accessible name — so without a title the image
    # renders unlinked and the heading is skipped.
    cover_alt = _esc(title) if title else ""
    if cover and href and title:
        cell.append(
            f'<a href="{_esc(href)}"><img src="{_esc(cover)}" width="100%" alt="{cover_alt}" /></a>'
        )
    elif cover:
        cell.append(f'<img src="{_esc(cover)}" width="100%" alt="{cover_alt}" />')
    if eyebrow:
        cell.append(f"<sub>{_esc(eyebrow)}</sub>")
    if title:
        cell.append(f"<h3>{_esc(title)}</h3>")
    badges = _card_badges(record, campaign)
    if badges:
        cell.append(f"<p>{badges}</p>")
    if tools:
        cell.append(f"<p>{' '.join(_tool_badge(tool) for tool in tools[:TOOL_LIMIT])}</p>")
    cell.append("</td>")
    return cell


def _project_card(record: dict) -> list[str]:
    """A featured card: site cover, track eyebrow, title, links and stack."""
    return _card_cell(
        record,
        _cover_url(record),
        TRACK_PLAIN_LABELS.get(_clean_text(record.get("track")), ""),
    )


def _cards_table(records: list[dict]) -> list[str]:
    """Two-column `<table>` of featured cards, two per row.

    Authored as raw HTML rather than a pipe table: a pipe cell cannot hold a
    1200×600 cover, and the reference this follows renders its catalogue the same
    way. An odd count is padded with an empty cell — a lone `<td width="50%">` in
    its own row stretches to the full width and the section stops reading as a grid.

    An empty list returns no lines: a stray `<table></table>` under a "0 projects"
    summary is markup with nothing to say.
    """
    if not records:
        return []
    lines = ["<table>"]
    for start in range(0, len(records), 2):
        pair = records[start : start + 2]
        lines.append("<tr>")
        for record in pair:
            lines.extend(_project_card(record))
        if len(pair) == 1:
            lines.append(CARD_CELL_EMPTY)
        lines.append("</tr>")
    lines.append("</table>")
    return lines


def _projects_in_track_order(registry: dict) -> list[tuple[str, dict]]:
    """Resolve the registry into (track, project) pairs, in render order.

    Mirrors ``build_projects_block``: per-track lists contribute their dict
    entries first, then the flat ``projects`` array is routed by its ``track``.
    """
    by_track: dict[str, list[dict]] = {track: [] for track in TRACK_ORDER}
    for track in TRACK_ORDER:
        items = registry.get(track)
        if isinstance(items, list):
            by_track[track].extend(project for project in items if isinstance(project, dict))
    for project in registry.get("projects") or []:
        if isinstance(project, dict) and project.get("track") in by_track:
            by_track[project["track"]].append(project)
    return [(track, project) for track in TRACK_ORDER for project in by_track[track]]


def _projects_in_display_order(
    registry: dict, stars: dict[str, int] | None = None
) -> list[tuple[str, dict]]:
    """Resolve the registry into (track, project) pairs, most-starred first.

    The catalogue is a leaderboard, not a syllabus: a reader scanning 31 cards
    spends the top of the section deciding whether to keep reading, so the repo
    with the most stars leads and the private / unstarred tail closes it. The
    sort is stable, so projects on the same star count keep the registry's track
    order instead of shuffling between builds.

    Without star counts (no token, offline run) the track order is returned
    untouched — the section must still render when the API cannot answer.
    """
    pairs = _projects_in_track_order(registry)
    if not stars:
        return pairs
    return sorted(pairs, key=lambda pair: -_project_stars(pair[1], stars))


def _track_counts(registry: dict) -> dict[str, int]:
    """Projects per track, resolved exactly as ``build_projects_block`` does.

    Counted from ``_projects_in_track_order`` rather than from the raw lists: the
    summary line, ``projects.svg`` and the number of cards must be one number, and
    two independent walkers of the same registry is how they drift.
    """
    counts: dict[str, int] = {track: 0 for track in TRACK_ORDER}
    for track, _ in _projects_in_track_order(registry):
        counts[track] += 1
    return counts


def projects_links(registry: dict) -> list[str]:
    """Distinct public URLs the All Projects block can render, first-seen order.

    Input to the CI link-liveness check. A catalogue card contributes four kinds —
    repo, case study, cover and demo — because all four are clicked or fetched on
    the rendered card, so a renamed asset is a dead card, not just a dead link. A
    private project's ``github`` is skipped (it 404s for anonymous requests) while
    its public cover, demo and case study are still checked.

    A Volta case contributes only repo and case study: its card carries no cover and
    the registry gives it no demo.
    """
    projects = [project for _, project in _projects_in_track_order(registry)]
    cases = [case for case in (registry.get("volta_cases") or []) if isinstance(case, dict)]
    links: list[str] = []
    seen: set[str] = set()

    def add(*urls: str) -> None:
        for value in urls:
            if value and value not in seen:
                seen.add(value)
                links.append(value)

    for record in projects:
        private = bool(record.get("private"))
        add(
            "" if private else _clean_text(record.get("github")),
            _clean_text(record.get("href")),
            _cover_url(record),
            _demo_url(record),
        )
    for case in cases:
        add(_clean_text(case.get("github")), _clean_text(case.get("href")))
    return links


# GEO surface: llms.txt and profile.json are the text twin of this profile. The
# SVG cards are pixels to a crawler, so an assistant, an ATS or an AI search index
# reading this repo saw badges and alt text and nothing it could quote. Both files
# are derived from the same registry as the cards, so the count in the prose, the
# count in the catalogue and the count in the machine layer cannot drift apart.
PROFILE_HOST = f"https://{SITE_HOST}"
GITHUB_URL = "https://github.com/NikitaBoyarkin"
LINKEDIN_URL = "https://linkedin.com/in/nikita-boyarkin"
LINKTREE_URL = "https://linktr.ee/lofinibo"
TELEGRAM_URL = "https://t.me/lofinibo"
BLOG_URL = f"{PROFILE_HOST}/notes/"
EMAIL = "boyarkin_yandex@mail.ru"

PROFILE_NAME = "Nikita Boyarkin"
PROFILE_ROLE = "Data / Product Analyst"

PROFILE_SUMMARY = (
    "Data / product analyst with a working portfolio of experiments, SQL pipelines and "
    "retention analyses, each written up as a public case study. Flagship: Volta Neobank — "
    "a KYC A/B at +5.72 pp conversion and EUR 208.5K modelled A/B impact over 12 months on "
    "synthetic data, plus EUR 282K retention LTV across 23 linked sub-cases."
)

TRACK_BLURBS = {
    "experiments": "A/B design, SRM checks, CUPED variance reduction and delta-method inference.",
    "analytics": "Funnel, cohort, retention and segmentation work, plus the SQL behind it.",
    "product": "Product-analytics cases: metric trees, churn and uplift targeting.",
    "engineering": "The portfolio site, self-hosted profile assets and reporting tooling.",
}

KNOWS_ABOUT = (
    "A/B testing",
    "CUPED",
    "Sample ratio mismatch checks",
    "SQL",
    "Python",
    "pandas",
    "Retention and cohort analysis",
    "RFM segmentation",
    "Product metrics",
    "Tableau",
    "dbt",
    "Streamlit",
)

LLMS_TXT_NAME = "llms.txt"
PROFILE_JSON_NAME = "profile.json"


def _case_url(record: dict) -> str:
    """The URL a reader follows to the argument behind a card."""
    return _clean_text(record.get("href")) or _clean_text(record.get("github"))


def _outcome_line(record: dict) -> str:
    """One quotable line per entry: the result if the registry has one, else the blurb."""
    return _pick(record, "result_en", "result") or _pick(record, "description_en", "description")


def _volta_cases(registry: dict) -> list[dict]:
    return [case for case in (registry.get("volta_cases") or []) if isinstance(case, dict)]


def build_llms_txt(registry: dict, generated: str = "") -> str:
    """Compact LLM index: who this is, what the work proves, where to read it.

    Track sections are syllabus order, not the star leaderboard the cards use: a
    reader of a text file is looking for coverage, not for the top repo.
    """
    pairs = _projects_in_track_order(registry)
    cases = _volta_cases(registry)
    counts = _track_counts(registry)
    total = sum(counts.values())
    tracks = sum(1 for count in counts.values() if count > 0)
    stamp = generated or datetime.now(timezone.utc).strftime("%Y-%m-%d")

    lines = [
        f"# {PROFILE_NAME} — {PROFILE_ROLE}",
        "",
        f"> {PROFILE_SUMMARY}",
        "",
        f"Last updated: {stamp}",
        f"Canonical: {PROFILE_HOST}/",
        f"Registry: {PROJECTS_REGISTRY_URL}",
        f'Preferred citation: "{PROFILE_NAME}, data and product analyst"',
        "",
        "## Availability",
        "",
        "Open to BI / product / data analyst roles. Currently learning Bayesian A/B testing "
        "and ClickHouse.",
        "",
        f"## Selected work ({total} projects across {tracks} track{'' if tracks == 1 else 's'})",
    ]
    for track in TRACK_ORDER:
        group = [project for pair_track, project in pairs if pair_track == track]
        if not group:
            continue
        lines += [
            "",
            f"### {TRACK_PLAIN_LABELS[track]} ({len(group)})",
            "",
            TRACK_BLURBS[track],
            "",
        ]
        for project in group:
            lines.append(
                f"- **{_pick(project, 'title_en', 'title')}** — "
                f"{_outcome_line(project)} ({_case_url(project)})"
            )
    if cases:
        lines += [
            "",
            f"## Volta Neobank — {len(cases)} linked case studies",
            "",
            "One simulated neobank, one argument: funnel, A/B, retention, segmentation and "
            "causal checks, each a separate case.",
            "",
        ]
        for case in cases:
            lines.append(
                f"- **{_pick(case, 'title_en', 'title')}** — "
                f"{_outcome_line(case)} ({_case_url(case)})"
            )
    lines += [
        "",
        "## Contact",
        "",
        f"- Portfolio: {PROFILE_HOST}/",
        f"- Blog: {BLOG_URL}",
        f"- LinkedIn: {LINKEDIN_URL}",
        f"- Telegram: {TELEGRAM_URL}",
        f"- Links: {LINKTREE_URL}",
        f"- GitHub: {GITHUB_URL}",
        f"- Email: {EMAIL}",
        "",
    ]
    return "\n".join(lines)


def _item_list(name: str, entries: list[dict]) -> dict:
    """Schema.org ItemList whose items are the works, not bare URLs."""
    return {
        "@type": "ItemList",
        "name": name,
        "numberOfItems": len(entries),
        "itemListElement": [
            {
                "@type": "ListItem",
                "position": index,
                "item": {
                    "@type": "CreativeWork",
                    "name": _pick(entry, "title_en", "title"),
                    "url": _case_url(entry),
                    "description": _outcome_line(entry),
                },
            }
            for index, entry in enumerate(entries, start=1)
        ],
    }


def build_profile_json(registry: dict) -> str:
    """JSON-LD document (Person + ItemLists) for AI search and ATS parsers.

    No timestamp: the file changes only when the work does, so a rebuild is a
    no-op and a diff means something.
    """
    projects = [project for _, project in _projects_in_track_order(registry)]
    cases = _volta_cases(registry)

    graph: list[dict] = [
        {
            "@type": "Person",
            "@id": f"{PROFILE_HOST}/#person",
            "name": PROFILE_NAME,
            "jobTitle": PROFILE_ROLE,
            "description": PROFILE_SUMMARY,
            "url": f"{PROFILE_HOST}/",
            "email": f"mailto:{EMAIL}",
            "sameAs": [GITHUB_URL, LINKEDIN_URL, LINKTREE_URL, TELEGRAM_URL],
            "knowsAbout": list(KNOWS_ABOUT),
        },
        _item_list("Portfolio case studies", projects),
    ]
    if cases:
        graph.append(_item_list("Volta Neobank case studies", cases))
    return (
        json.dumps(
            {"@context": "https://schema.org", "@graph": graph}, ensure_ascii=False, indent=2
        )
        + "\n"
    )


# Audit gate — every claim this repo makes about its own artifacts that a local
# check can confirm. Network liveness of project links is a separate CI job; the
# checks here are deterministic, so a PR can run them without a token.
RAW_ASSET_PREFIX = f"https://raw.githubusercontent.com/{DEFAULT_USER}/{DEFAULT_USER}/main/"
_RAW_ASSET_RE = re.compile(re.escape(RAW_ASSET_PREFIX) + r"([A-Za-z0-9._-]+)")
README_PROJECT_CLAIM_RE = re.compile(r"\*\*(\d+) projects\*\*")
README_VOLTA_CLAIM_RE = re.compile(r"\*\*(\d+) Volta case studies\*\*")
# Generated blocks restate counts from the registry; anything outside them is
# hand-written and drifts the first time a project is added (README said 31 while
# the registry rendered 35). The rule is therefore: a count belongs to a block,
# not to prose.
GENERATED_REGIONS = (
    ("<!-- HERO:START -->", "<!-- HERO:END -->"),
    ("<!-- ALL-PROJECTS:START -->", "<!-- ALL-PROJECTS:END -->"),
    ("<!-- CARDS:START -->", "<!-- CARDS:END -->"),
    ("<!-- TEXT-VERSION:START -->", "<!-- TEXT-VERSION:END -->"),
    ("<!-- RECENT-POSTS-LIST:START -->", "<!-- RECENT-POSTS-LIST:END -->"),
    ("<!-- LAST-REFRESHED:START -->", "<!-- LAST-REFRESHED:END -->"),
)
README_PROSE_COUNT_RE = re.compile(r"\b\d+\s+(?:projects|Volta case studies)\b")
LLMS_HEADER_RE = re.compile(
    r"^## Selected work \((\d+) projects across (\d+) tracks?\)$", re.MULTILINE
)
LLMS_VOLTA_RE = re.compile(r"^## Volta Neobank — (\d+) linked case studies$", re.MULTILINE)

# Claim in docs/development.md and prd-v2 REQ-018: the contribution map stays
# under 80 KB. Nothing enforced it until this gate. Every variant is budgeted, not
# just the desktop-light one: the mobile map carries an extra legend, so it is the
# largest file of the four.
ASSET_BUDGET_BYTES = {f"metrics{suffix}.svg": 80 * 1024 for suffix, _, _ in CARD_VARIANTS}


def referenced_assets(text: str) -> set[str]:
    """Repo-root assets a markdown file points at, by file name."""
    return set(_RAW_ASSET_RE.findall(text))


# Reading numbers back out of a rendered card. stats.svg emits each figure as
# `><label></text>` followed by `><value></text>` inside one <g>, so the label
# anchors its own value — no positional guessing.
_CARD_VALUE_RE = re.compile(r">([^<>]+)</text>\s*<text[^>]*>([^<>]+)</text>")
# The outlined cards keep their strings in a <metadata> twin, one per line, in
# document order; these are the labels whose next line is the figure.
_METADATA_TEXT_RE = re.compile(r"<metadata[^>]*id='card-text'[^>]*>(.*?)</metadata>", re.DOTALL)
CARD_LABELS = frozenset(
    {
        "Contributions",
        "Public Repos",
        "Followers",
        "Current Streak",
        "Longest Streak",
        "Active Since",
    }
)
TEXT_TOTAL_RE = re.compile(r"(\d+) contributions in the last year")
TEXT_WEEK_RE = re.compile(r"(\d+) in the last 7 days")
TEXT_CURRENT_RE = re.compile(r"Current streak (\d+) days")
TEXT_LONGEST_RE = re.compile(r"longest (\d+) days")
README_WEEK_RE = re.compile(r"(\d+) contributions in the last 7 days")


def card_values(svg: str) -> dict[str, str]:
    """label -> value for a stats-style card, read from the SVG itself.

    Committed cards are outlined, so the label/value pairing is read from the
    metadata twin the outliner writes; a text-era card (or a builder's return
    value, which tests still use) falls back to the adjacent ``<text>`` pair.
    """
    metadata = _METADATA_TEXT_RE.search(svg)
    if metadata:
        lines = [
            unescape(line.strip(), {"&apos;": "'", "&quot;": '"'})
            for line in metadata.group(1).splitlines()
            if line.strip()
        ]
        pairs: dict[str, str] = {}
        for index, line in enumerate(lines[:-1]):
            if line in CARD_LABELS:
                pairs[line] = lines[index + 1]
        return pairs
    return {label.strip(): value.strip() for label, value in _CARD_VALUE_RE.findall(svg)}


def _audit_text_version(root: Path, readme: str) -> list[str]:
    """The prose restatement of the cards must equal the cards.

    Six cards are pictures of numbers. The text version exists so those numbers
    survive a screen reader; that only holds while the two agree, and they are
    written by two different code paths from the same `days`. This is the check
    that keeps them equal after a data refresh.
    """
    problems: list[str] = []
    if TEXT_VERSION_START not in readme:
        return ["README has no TEXT-VERSION block; the activity numbers are pictures only"]
    block = readme.split(TEXT_VERSION_START, 1)[1].split(TEXT_VERSION_END, 1)[0]

    if not TEXT_TOTAL_RE.search(block):
        problems.append("text version states no yearly total")
    if not TEXT_WEEK_RE.search(block):
        problems.append("text version states no 7-day total")

    stats_path = root / "stats.svg"
    if not stats_path.exists():
        return problems
    values = card_values(stats_path.read_text(encoding="utf-8"))

    checks = (
        (TEXT_TOTAL_RE, "Contributions", "yearly total"),
        (TEXT_CURRENT_RE, "Current Streak", "current streak"),
        (TEXT_LONGEST_RE, "Longest Streak", "longest streak"),
    )
    for pattern, label, what in checks:
        match = pattern.search(block)
        card_value = values.get(label)
        if match and card_value and match.group(1) != card_value:
            problems.append(
                f"text version says {what} {match.group(1)}, stats.svg renders {card_value}"
            )

    # The refresh line is written on every run; the text block only when the cards
    # are rebuilt. A disagreement means one of them went stale.
    week_match = TEXT_WEEK_RE.search(block)
    refresh_match = README_WEEK_RE.search(readme)
    if week_match and refresh_match and week_match.group(1) != refresh_match.group(1):
        problems.append(
            f"text version says {week_match.group(1)} in the last 7 days, "
            f"the refresh line says {refresh_match.group(1)}"
        )
    return problems


def hand_written_readme(readme: str) -> str:
    """README with every generated block removed — i.e. the text a human edits."""
    prose = readme
    for start, end in GENERATED_REGIONS:
        prose = re.sub(re.escape(start) + r".*?" + re.escape(end), "", prose, flags=re.DOTALL)
    return prose


def audit_repo(root: Path = REPO_ROOT) -> list[str]:
    """Return one problem per broken claim; empty list means the gate passes."""
    problems: list[str] = []
    readme_path = root / "README.md"
    llms_path = root / LLMS_TXT_NAME
    json_path = root / PROFILE_JSON_NAME

    for path in (readme_path, llms_path, json_path):
        if not path.exists():
            problems.append(f"{path.name} is missing")
    if problems:
        return problems

    readme = readme_path.read_text(encoding="utf-8")
    llms = llms_path.read_text(encoding="utf-8")

    for name in sorted(referenced_assets(readme)):
        if not (root / name).exists():
            problems.append(f"README references {name}, which is not in the repo")

    referenced = referenced_assets(readme)
    for svg in sorted(path.name for path in root.glob("*.svg")):
        if svg not in referenced and svg not in readme:
            problems.append(f"{svg} is committed but no surface references it")

    # Four variants or none: a card that ships only its desktop-light file renders
    # as a bright cream band on a dark phone, which is the defect this gate exists
    # to keep from coming back. Content is parsed too — a truncated or namespaced
    # wrong file would be published as a broken image, and write_asset's own check
    # cannot see a file that a checkout or a bad merge damaged.
    for name in card_filenames():
        path = root / name
        if not path.exists():
            problems.append(f"card variant {name} is missing")
            continue
        if name not in referenced:
            problems.append(f"README never offers {name}; <picture> needs all four variants")
        try:
            parsed = ET.fromstring(path.read_text(encoding="utf-8"))
        except ET.ParseError as exc:
            problems.append(f"{name} is not well-formed XML: {exc}")
            continue
        if parsed.tag != f"{{{SVG_NS}}}svg":
            problems.append(f"{name} is not a namespaced SVG document")
        # Text is outlined at write time: a card that still carries <text> renders
        # in the reader's font, which is how the mobile monthly title ended up
        # outside its own box on Linux.
        body = path.read_text(encoding="utf-8")
        if "<text" in body:
            problems.append(f"{name} still contains <text>; card text must be outlined")
        elif "id='card-text'" not in body:
            problems.append(f"{name} has no card-text metadata twin; outlined strings are lost")

    for name, budget in ASSET_BUDGET_BYTES.items():
        path = root / name
        if path.exists() and path.stat().st_size > budget:
            problems.append(f"{name} is {path.stat().st_size} B, over the {budget} B budget")

    problems.extend(_audit_text_version(root, readme))

    for match in README_PROSE_COUNT_RE.finditer(hand_written_readme(readme)):
        problems.append(
            f"README states '{match.group(0)}' by hand; the generated block owns that "
            "count, so drop the number or move it inside a generated block"
        )

    header = LLMS_HEADER_RE.search(llms)
    if not header:
        problems.append("llms.txt has no '## Selected work (N projects across M tracks)' header")
    else:
        projects = int(header.group(1))
        for claim in README_PROJECT_CLAIM_RE.findall(readme):
            if int(claim) != projects:
                problems.append(f"README claims {claim} projects, llms.txt says {projects}")

    volta_header = LLMS_VOLTA_RE.search(llms)
    if volta_header:
        cases = int(volta_header.group(1))
        for claim in README_VOLTA_CLAIM_RE.findall(readme):
            if int(claim) != cases:
                problems.append(f"README claims {claim} Volta case studies, llms.txt says {cases}")

    try:
        document = json.loads(json_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        problems.append(f"profile.json is not valid JSON: {exc}")
        return problems
    graph = document.get("@graph") or []
    people = [node for node in graph if node.get("@type") == "Person"]
    if not people:
        problems.append("profile.json has no Person node")
    elif len(people[0].get("sameAs") or []) < 3:
        problems.append("profile.json Person has fewer than 3 sameAs profiles")
    lists = {node.get("name"): node for node in graph if node.get("@type") == "ItemList"}
    portfolio = lists.get("Portfolio case studies")
    if portfolio is None:
        problems.append("profile.json has no 'Portfolio case studies' ItemList")
    elif header and portfolio.get("numberOfItems") != int(header.group(1)):
        problems.append(
            f"profile.json lists {portfolio.get('numberOfItems')} projects, "
            f"llms.txt says {header.group(1)}"
        )
    return problems


def build_projects_svg(
    registry: dict,
    stars: dict[str, int] | None = None,
    layout: str = DESKTOP,
) -> str:
    """Stacked-track overview card for the All Projects section.

    Self-contained and vector-only, like the other cards. It uses the same cream
    ground as the rest of the README, so the projects section opens on the shared
    card treatment instead of flipping to an inverted band. Only the three brand
    tokens appear — tracks are told apart by accent opacity alone.
    The accessible name enumerates the project titles in the same order the
    catalogue renders them, so a screen reader hears the portfolio rather than a
    bare count.
    """
    counts = _track_counts(registry)
    total = sum(counts.values())
    active = [(track, counts[track]) for track in TRACK_ORDER if counts[track] > 0]
    volta = len(registry.get("volta_cases") or [])
    titles = [
        title
        for title in (
            _pick(project, "title_en", "title")
            for _, project in _projects_in_display_order(registry, stars)
        )
        if title
    ]

    if layout == MOBILE:
        W, H = 360, 150
        bar_x, bar_y, bar_w, bar_h = 12, 60, 336, 26
        header_x, header_y, header_fs = 12, 30, 12
        legend_cols, legend_step, legend_x0 = 2, 168, 12
        legend_rows, legend_fs = (100, 122), 11
    else:
        W, H = 800, 150
        bar_x, bar_y, bar_w, bar_h = 20, 84, 760, 30
        header_x, header_y, header_fs = 24, 37, 16
        legend_cols, legend_step, legend_x0 = 4, 190, bar_x
        legend_rows, legend_fs = (131,), 13
    # Cream field #f8f2da (module BG) with blue ink #1400c3 (module TEXT_MAIN):
    # the same pairing as every other README card.
    card_bg, card_ink, card_accent = BG, TEXT_MAIN, ACCENT
    tones = ("1", "0.82", "0.64", "0.46")

    if total > 0:
        header = f"{total} projects · {len(active)} tracks"
        if volta > 0:
            header += f" · {volta} Volta case studies"
    else:
        header = "0 projects"

    if total > 0:
        segments = ""
        cursor = float(bar_x)
        for i, (track, count) in enumerate(active):
            seg_w = bar_w * count / total
            segments += (
                f"    <rect x='{cursor:.1f}' y='{bar_y}' width='{seg_w:.1f}' "
                f"height='{bar_h}' fill='{card_accent}' fill-opacity='{tones[i % len(tones)]}'>"
                f"<title>{_esc(TRACK_PLAIN_LABELS[track])}: {count}</title></rect>\n"
            )
            cursor += seg_w
    else:
        segments = (
            f"    <rect x='{bar_x}' y='{bar_y}' width='{bar_w}' height='{bar_h}' rx='4' "
            f"fill='{card_ink}' fill-opacity='{FAINT_OP}'/>\n"
        )

    if active:
        legend = ""
        for i, (track, count) in enumerate(active):
            # Desktop runs one row of four; mobile wraps to two rows of two, so the
            # 11 px labels never collide inside a 360 px card.
            row, col = divmod(i, legend_cols)
            lx = legend_x0 + col * legend_step
            ly = legend_rows[row % len(legend_rows)]
            legend += (
                f"    <rect x='{lx}' y='{ly - 9}' width='{legend_fs - 2}' height='{legend_fs - 2}' rx='2' "
                f"fill='{card_accent}' fill-opacity='{tones[i % len(tones)]}'/>\n"
                f"    <text x='{lx + legend_fs + 4}' y='{ly}' fill='{card_ink}' fill-opacity='{MUTED_OP}' "
                f"font-family='Segoe UI, Ubuntu, sans-serif' font-size='{legend_fs}px'>"
                f"{_esc(TRACK_PLAIN_LABELS[track])}: {count}</text>\n"
            )
    else:
        legend = (
            f"    <text x='{bar_x}' y='{legend_rows[0]}' fill='{card_ink}' fill-opacity='{MUTED_OP}' "
            f"font-family='Segoe UI, Ubuntu, sans-serif' font-size='{legend_fs}px'>No projects yet</text>\n"
        )

    alt = f"Portfolio overview: {total} projects across {len(active)} tracks"
    if volta > 0:
        alt += f" plus {volta} Volta Neobank case studies"
    if titles:
        alt += " — " + ", ".join(titles)

    svg = f"""\
    <svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 {W} {H}' width='{W}' height='{H}'
         role="img" aria-label='{_esc(alt)}'>
      <title>{_esc(alt)}</title>
      <rect fill='{card_bg}' width='{W}' height='{H}' rx='8'/>
      <text x='{header_x}' y='{header_y}' fill='{card_ink}' font-family='Segoe UI, Ubuntu, sans-serif'
            font-size='{header_fs}px' font-weight='700' letter-spacing='0.3'>{_esc(header)}</text>
    {segments}  {legend}    <rect x='{bar_x}' y='{bar_y}' width='{bar_w}' height='{bar_h}'
          rx='4' fill='none' stroke='{card_ink}' stroke-opacity='{FAINT_OP}' stroke-width='1'/>
    </svg>
    """
    return textwrap.dedent(svg).strip()


_MD_ESCAPE_RE = re.compile(r"([\\`*_{}\[\]<>])")


def _md_text(value: object) -> str:
    """Escape markdown control characters in registry prose.

    Titles carry ``&`` and result sentences carry ``<``, ``%`` and ``_``; a raw
    one collapses a bold run or opens a tag in the rendered README. The backslash
    escape is the form GitHub's parser honours inside a list item.
    """
    return _MD_ESCAPE_RE.sub(r"\\\1", _clean_text(value))


def _result_line(record: dict) -> str:
    """The registry's own result sentence, EN first — never the description.

    A featured card that shows its blurb hides its point. A case whose registry
    entry has no result renders without a line instead of borrowing a description.
    """
    return _pick(record, "result_en", "result")


def _split_featured(
    pairs: list[tuple[str, dict]],
) -> tuple[list[tuple[str, dict]], list[tuple[str, dict]]]:
    """Split (track, project) pairs into the curated tier and the tail.

    ``FEATURED_SLUGS`` wins in its authored order. If the registry is missing some
    of those slugs — a renamed project, a trimmed fixture — the tier is topped up
    from the display order (most-starred first) so the section never shrinks to a
    lone card. The tail keeps the display order it was given, so the index stays
    a leaderboard within each track.
    """
    by_slug: dict[str, tuple[str, dict]] = {}
    tail: list[tuple[str, dict]] = []
    for pair in pairs:
        slug = _clean_text(pair[1].get("slug"))
        if slug and slug in FEATURED_SLUGS and slug not in by_slug:
            by_slug[slug] = pair
        else:
            tail.append(pair)

    featured = [by_slug[slug] for slug in FEATURED_SLUGS if slug in by_slug]
    missing = len(FEATURED_SLUGS) - len(featured)
    if missing > 0:
        featured.extend(tail[:missing])
        tail = tail[missing:]
    return featured, tail


def _compact_links(record: dict, campaign: str) -> str:
    """One text link row — code, case study, demo — for the index.

    Replaces the badge row: six shields images per card across 25 taken projects
    is ~150 network requests for links a reader clicks once. The case study and
    demo are site URLs, so they keep the section's UTM bucket.
    """
    slug = record.get("slug")
    parts: list[str] = []
    github = "" if record.get("private") else _clean_text(record.get("github"))
    if github:
        parts.append(f"[Code]({github})")
    href = _clean_text(record.get("href"))
    if href:
        parts.append(f"[Case study]({_utm(href, campaign, slug)})")
    demo = _demo_url(record)
    if demo:
        parts.append(f"[Demo]({_utm(demo, campaign, slug)})")
    return " · ".join(parts)


def _compact_entry(record: dict, campaign: str, *, with_result: bool = True) -> str:
    """One markdown list item: ``**Title** — result · code · case study``.

    The result is the registry's, so the index and ``llms.txt`` state the same
    fact in the same language. A trailing period is dropped because the line
    continues into links.
    """
    title = _pick(record, "title_en", "title")
    if not title:
        return ""
    line = f"- **{_md_text(title)}**"
    result = _result_line(record) if with_result else ""
    result = result.strip().rstrip(".")
    if result and result.lower() != title.lower():
        line += f" — {_md_text(_clamp_note(result, INDEX_RESULT_CHARS))}"
    links = _compact_links(record, campaign)
    if links:
        line += f" · {links}"
    return line


def _tail_grids(pairs: list[tuple[str, dict]]) -> list[str]:
    """One card grid per track, so every table reads like Selected work.

    The category is the grouping, not a column: each track gets its own heading
    and its own two-column card table, built by the same ``_project_card`` as the
    featured tier. A single grid would need track eyebrows alone to carry the
    grouping a reader scans for.
    """
    lines: list[str] = []
    for track in TRACK_ORDER:
        group = [project for pair_track, project in pairs if pair_track == track]
        if not group:
            continue
        lines.append(f"**{TRACK_PLAIN_LABELS[track]} ({len(group)} more)**")
        lines.append("")
        lines.extend(_cards_table(group))
        lines.append("")
    return lines


def _compact_volta_index(cases: list[dict]) -> list[str]:
    """Layer-grouped text index of the 23 Volta sub-cases.

    Same order the cards used: depth, not stars. Each line keeps the case-study
    link (the evidence) and the repo (the code); descriptions stay in the case.
    """
    groups: list[tuple[str, list[dict]]] = []
    for layer, label in LAYER_PLAIN_LABELS.items():
        group = [case for case in cases if _clean_text(case.get("layer")) == layer]
        if group:
            groups.append((label, group))
    # A case with no layer (or one this build does not know) must still render:
    # dropping it would make the appendix disagree with the stated case count.
    unlayered = [case for case in cases if _clean_text(case.get("layer")) not in LAYER_PLAIN_LABELS]
    if unlayered:
        groups.append(("Cases", unlayered))

    lines: list[str] = []
    for label, group in groups:
        lines.append(f"**{label} ({len(group)})**")
        lines.append("")
        lines.extend(entry for entry in (_compact_entry(c, "volta") for c in group) if entry)
        lines.append("")
    return lines


def _variant_media(suffix: str) -> str:
    """The media query that selects one variant, derived from its file suffix."""
    parts = []
    if "mobile" in suffix:
        # 600px is the breakpoint GitHub's own README column crosses; above it the
        # desktop composition is already at 1:1 and shrinking it would only cost.
        parts.append("(max-width: 600px)")
    if "dark" in suffix:
        parts.append("(prefers-color-scheme: dark)")
    return " and ".join(parts)


def card_picture_html(
    stem: str, alt: str, *, width: str | None = None, height: int | None = None
) -> str:
    """`<picture>` block for one card: four sources, desktop-light as the fallback.

    A single `<img>` cannot react to the reader's theme or viewport — GitHub serves
    the SVG as an image and the CSS inside it cannot see the page. `<picture>` moves
    the choice to the browser, which is the only place that knows both facts.

    Source order is load-bearing: the first matching query wins, so narrow+dark is
    declared before narrow, which is declared before dark. The trailing `<img>`
    carries the intrinsic attributes and the alt text, so a reader on an old client
    still gets a working image and a screen reader gets the words.
    """
    lines = ["<picture>"]
    for suffix, _palette, _layout in CARD_VARIANTS:
        if not suffix:
            continue
        lines.append(
            f'  <source media="{_variant_media(suffix)}" '
            f'srcset="{RAW_ASSET_PREFIX}{stem}{suffix}.svg" />'
        )
    attrs = ""
    if width is not None:
        attrs += f' width="{width}"'
    if height is not None:
        attrs += f' height="{height}"'
    lines.append(f'  <img{attrs} src="{RAW_ASSET_PREFIX}{stem}.svg" alt="{_esc(alt)}" />')
    lines.append("</picture>")
    return "\n".join(lines)


# The activity cards, in the order the section reads them. Alt text is the whole
# accessible surface for a card, so each line says what the picture argues, not
# what it contains.
ACTIVITY_CARDS: tuple[tuple[str, str, dict], ...] = (
    (
        "stats",
        "GitHub stats: total contributions, public repos, followers, current and "
        "longest streak, and the year the account started",
        {"height": 195},
    ),
    (
        "top-languages",
        "Top languages by bytes of public, non-fork code, as a donut with a legend",
        {},
    ),
    (
        "metrics",
        "One year of contributions as a calendar heatmap, one tile per day",
        {},
    ),
    (
        "monthly-activity",
        "Contributions per month over the last twelve months, as vertical bars",
        {},
    ),
    (
        "contribution-types",
        "Contributions by type: commits, pull requests, issues and code reviews",
        {},
    ),
    (
        "activity",
        "Contributions per day over the last thirty days, as a line",
        {},
    ),
)

ACTIVITY_CARDS_START = "<!-- CARDS:START -->"
ACTIVITY_CARDS_END = "<!-- CARDS:END -->"


def build_activity_cards_block() -> str:
    """The six activity cards, each as a theme- and width-aware <picture>."""
    blocks = []
    for stem, alt, attrs in ACTIVITY_CARDS:
        blocks.append('<p align="center">')
        blocks.append(card_picture_html(stem, alt, **attrs))
        blocks.append("</p>")
    return "\n".join(blocks)


HERO_CARD_START = "<!-- HERO:START -->"
HERO_CARD_END = "<!-- HERO:END -->"


def build_hero_block() -> str:
    """The header banner, same contract as every other card."""
    hero_alt = f"{HERO_NAME} — {HERO_ROLE}. {HERO_TAGLINE[0]} {HERO_TAGLINE[1]}"
    return '<p align="center">\n' + card_picture_html("hero", hero_alt, width="100%") + "\n</p>"


def _replace_marker_block(content: str, start: str, end: str, block: str) -> str:
    """Swap a marker-delimited block, appending it when the markers are gone."""
    pattern = re.compile(re.escape(start) + r".*?" + re.escape(end), re.DOTALL)
    replacement = f"{start}\n{block}\n{end}"
    if pattern.search(content):
        return pattern.sub(lambda _: replacement, content)
    return content


def build_projects_block(registry: dict, stars: dict[str, int] | None = None) -> str:
    """Render the marker-inner markdown for the 'All Projects' section.

    Two registry shapes are accepted: a single ``projects`` array whose entries
    carry a ``track`` field (the frozen site contract), and one list per track
    keyed by name. ``stars`` (``extract_repo_stars``) decides the order of the
    text index — most-starred first, ties keeping track order.

    The section is tiered. ``FEATURED_SLUGS`` render as full cards in a two-column
    grid — picture, name, links and stack, with no extra prose line. Every other
    project collapses into per-track card grids under a ``<details>``. The
    ``volta_cases`` list folds into a second collapsible text index with one
    result sentence per case, still ordered by depth: those are one product's
    layers, not competing repos.
    """
    pairs = _projects_in_display_order(registry, stars)
    featured, tail = _split_featured(pairs)
    counts = _track_counts(registry)
    total = sum(counts.values())
    track_total = sum(1 for count in counts.values() if count > 0)
    volta = [case for case in (registry.get("volta_cases") or []) if isinstance(case, dict)]

    lines: list[str] = ["### 🗂️ All Projects", ""]
    lines.append('<p align="center">')
    lines.append(
        "  "
        + card_picture_html(
            "projects",
            f"Portfolio overview: {total} projects across {track_total} tracks "
            f"plus {len(volta)} Volta Neobank case studies",
            width="100%",
        ).replace("\n", "\n  ")
    )
    lines.append("</p>")
    lines.append("")

    if featured:
        lines.extend(_cards_table([project for _, project in featured]))

    if tail:
        while lines and lines[-1] == "":
            lines.pop()
        lines.append("")
        lines.append("<details>")
        lines.append(f"<summary><b>📚 The other {len(tail)} projects</b></summary>")
        lines.append("")
        # One card grid per track: the category is the grouping, so it is the
        # heading above a table shaped exactly like Selected work. The block
        # stays collapsed because 25 more cards above Activity is length nobody
        # scrolls before deciding whether to keep reading.
        lines.extend(_tail_grids(tail))
        lines.append("</details>")

    if volta:
        while lines and lines[-1] == "":
            lines.pop()
        lines.append("")
        lines.append("<details>")
        lines.append(
            f"<summary><b>🏦 Volta Neobank — {len(volta)} case studies · "
            f"{VOLTA_HEADLINE}</b></summary>"
        )
        lines.append("")
        lines.extend(_compact_volta_index(volta))
        lines.append("</details>")

    return "\n".join(lines).rstrip("\n") + "\n"


_ALL_PROJECTS_RE = re.compile(
    rf"{re.escape(ALL_PROJECTS_START)}.*?{re.escape(ALL_PROJECTS_END)}",
    re.DOTALL,
)


def sync_projects_block(content: str, block: str) -> str:
    """Place a generated projects block into README content, idempotently.

    Existing markers are replaced in place; otherwise the block is inserted just
    above the Activity section — where it sits in the shipped README, after
    "Currently" — or appended at EOF as a last resort.
    """
    body = block.strip("\n")
    replacement = f"{ALL_PROJECTS_START}\n{body}\n{ALL_PROJECTS_END}"
    if _ALL_PROJECTS_RE.search(content):
        return _ALL_PROJECTS_RE.sub(lambda _: replacement, content)
    activity_heading = "### ⚡ Activity"
    if activity_heading in content:
        return content.replace(activity_heading, f"{replacement}\n\n{activity_heading}", 1)
    if content.endswith("\n"):
        return content + "\n" + replacement + "\n"
    return content + "\n\n" + replacement + "\n"


TEXT_VERSION_START = "<!-- TEXT-VERSION:START -->"
TEXT_VERSION_END = "<!-- TEXT-VERSION:END -->"


def build_text_version_block(days: list[dict]) -> str:
    """The activity numbers as prose, for screen readers and reader mode.

    Six of the eight cards are pictures of numbers. A picture is not text: it does
    not survive a screen reader, a text-only client, or Ctrl-F. This block restates
    the same figures from the same `days` the cards are drawn from, so the two
    cannot disagree — and the audit gate compares them.
    """
    total, current, longest = compute_streaks(days)
    week = sum(d["contributionCount"] for d in days[-7:])
    month = sum(d["contributionCount"] for d in days[-30:])
    active = sum(1 for d in days if d["contributionCount"] > 0)
    return "\n".join(
        (
            "**Activity as text.** "
            f"{total} contributions in the last year across {active} active days. "
            f"{week} in the last 7 days, {month} in the last 30. "
            f"Current streak {current} days, longest {longest} days.",
        )
    )


def update_readme_refresh_block(
    days: list[dict],
    projects_block: str | None = None,
) -> bool:
    """Refresh the 'Last refreshed' marker block in README.

    The timestamp changes every run, so the README always carries a diff and
    git-auto-commit produces a MEANINGFUL commit each day — replacing the
    empty keepalive commits that game the streak (TOS risk mitigation).
    """
    readme_path = REPO_ROOT / "README.md"
    content = readme_path.read_text(encoding="utf-8")
    week = sum(d["contributionCount"] for d in days[-7:])
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    block = (
        f"<!-- LAST-REFRESHED:START -->\n"
        f"_Last refreshed: {now} \u00b7 {week} contributions in the last 7 days_\n"
        f"<!-- LAST-REFRESHED:END -->"
    )
    pattern = re.compile(r"<!-- LAST-REFRESHED:START -->.*?<!-- LAST-REFRESHED:END -->", re.DOTALL)
    if pattern.search(content):
        new_content = pattern.sub(lambda _: block, content)
    else:
        # Fallback: insert under the Activity header if the marker was removed.
        new_content = content.replace(
            "### \u26a1 Activity\n",
            f"### \u26a1 Activity\n\n{block}\n\n",
            1,
        )
    # One write, several repairs: the notes table and the All Projects section are
    # both rendered here from their upstream sources (site RSS, site registry).
    try:
        notes = fetch_notes()
    except RuntimeError as exc:
        print(f"notes: {exc}; leaving the notes block as-is")
        notes = None
    new_content = render_notes_table(new_content, notes)
    # Card markup is generated, not hand-maintained: 32 files and 32 srcset lines
    # drift the moment one is edited by hand, and the audit gate reads this markup.
    new_content = _replace_marker_block(
        new_content, HERO_CARD_START, HERO_CARD_END, build_hero_block()
    )
    new_content = _replace_marker_block(
        new_content, ACTIVITY_CARDS_START, ACTIVITY_CARDS_END, build_activity_cards_block()
    )
    new_content = _replace_marker_block(
        new_content, TEXT_VERSION_START, TEXT_VERSION_END, build_text_version_block(days)
    )
    if projects_block is not None:
        new_content = sync_projects_block(new_content, projects_block)
    if new_content == content:
        print("README already up to date")
        return False
    tmp_readme = readme_path.with_name(readme_path.name + ".tmp")
    tmp_readme.write_text(new_content, encoding="utf-8")
    os.replace(tmp_readme, readme_path)
    print(f"Refreshed README (refresh + notes + projects): {now} ({week} c/7d)")
    return True


INPUT_KEYS = ("user", "languages", "stars", "registry")


def load_inputs(path: Path) -> dict:
    """Read a ``--dump`` recording back into the four inputs the build needs.

    A recorded render is how the whole pipeline is exercised on a PR without a
    token: same builders, same outline step, same budgets — only GitHub is absent.
    """
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise SystemExit(f"cannot read recorded inputs {path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise SystemExit(f"recorded inputs {path} are not valid JSON: {exc}") from exc
    missing = [key for key in INPUT_KEYS if key not in payload]
    if missing:
        raise SystemExit(f"recorded inputs {path} are missing {', '.join(missing)}")
    return {
        "user": payload["user"],
        "languages": [tuple(item) for item in payload["languages"]],
        "stars": payload["stars"],
        "registry": payload["registry"],
    }


def main() -> None:
    global DRY_RUN, USER
    parser = argparse.ArgumentParser(description="Build self-hosted profile assets.")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print planned writes without modifying files",
    )
    parser.add_argument(
        "--user",
        default=USER,
        help=f"GitHub login to render (default: {DEFAULT_USER})",
    )
    parser.add_argument(
        "--print-project-links",
        action="store_true",
        help="print one project URL per line and exit (CI link-liveness check)",
    )
    parser.add_argument(
        "--registry",
        default=PROJECTS_REGISTRY_URL,
        help="path or URL to the projects registry JSON (default: live site)",
    )
    parser.add_argument(
        "--audit",
        action="store_true",
        help="check committed artifacts against local claims and exit 1 on drift (no network)",
    )
    parser.add_argument(
        "--data",
        default=None,
        help="render from a recorded inputs JSON instead of GitHub (needs --out)",
    )
    parser.add_argument(
        "--dump",
        default=None,
        help="write the collected inputs to this path, replayable with --data",
    )
    parser.add_argument(
        "--out",
        default=None,
        help="write assets to this directory instead of the repository root",
    )
    args = parser.parse_args()
    if args.audit:
        problems = audit_repo()
        for problem in problems:
            print(f"audit: {problem}", file=sys.stderr)
        if problems:
            raise SystemExit(1)
        print("audit: clean")
        return
    if args.print_project_links:
        # Registry-only path: no GraphQL, no token — so CI can check project
        # links even when the reads quota is exhausted.
        try:
            registry = load_projects_registry(args.registry)
        except (RuntimeError, urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            print(f"could not load projects registry: {exc}", file=sys.stderr)
            raise SystemExit(1) from exc
        for url in projects_links(registry):
            print(url)
        return
    DRY_RUN = args.dry_run
    USER = args.user
    if DRY_RUN:
        print("[dry-run] no files will be written")

    out_root = Path(args.out).expanduser() if args.out else REPO_ROOT
    if args.out:
        out_root.mkdir(parents=True, exist_ok=True)
    recorded = load_inputs(Path(args.data)) if args.data else None
    if args.data and not args.out:
        # Rendering from a recording into the repo would rewrite README from stale
        # data; keep the fixture path strictly a preview.
        raise SystemExit("--data needs --out DIR: a recorded render never touches the repo")

    if recorded is not None:
        print(f"Rendering from recorded inputs ({args.data}); no network, no token")
        user_data = recorded["user"]
        langs = recorded["languages"]
        stars = recorded["stars"]
        registry = recorded["registry"]
    else:
        print(f"Fetching user data for {USER}...")
        try:
            user_data = fetch_user_data()
        except GitHubUnavailable as exc:
            # Transient-only, mirroring the projects-registry policy below: a
            # scheduled refresh must not go red (or churn files) because GitHub's API
            # had a bad minute. A bad token or GraphQL error is NOT caught here and
            # still exits non-zero; the ::warning:: keeps the skip visible in the
            # Actions summary instead of a silent stale profile.
            print(f"::warning::GitHub API unavailable; profile assets left untouched: {exc}")
            return
        days = extract_contributions(user_data)
        total, current, longest = compute_streaks(days)
        print(f"total={total} current={current} longest={longest}")

        # Everything that can fail on the network or inside a builder runs BEFORE the
        # first write: a raise between two write_asset calls used to leave half the
        # cards refreshed, half stale, and README unrefreshed.
        try:
            langs = fetch_languages()
        except (RuntimeError, urllib.error.URLError, TimeoutError):
            # A silent skip left a stale card behind on a green CI run.
            logging.exception("top-languages.svg could not be generated")
            raise
        print(f"top-languages: {len(langs)} languages")

        # Stars decide the catalogue order, so a run that cannot read them must not
        # silently ship a differently-ordered section: fail like any other missing
        # input, before the first write.
        stars = fetch_repo_stars()
        print(f"stars: {len(stars)} public repos")

        # A profile rebuild must not fail because the site registry is briefly
        # unreachable: fetch the block, but on any failure leave README as-is.
        registry = None
        try:
            registry = load_projects_registry(args.registry)
        except (RuntimeError, urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            logging.warning("projects registry unavailable; README block left untouched: %s", exc)

    if args.dump:
        # The same payload `--data` reads, so a failed or surprising run can be
        # replayed offline instead of re-asking GitHub for the same numbers.
        Path(args.dump).write_text(
            json.dumps(
                {"user": user_data, "languages": langs, "stars": stars, "registry": registry},
                ensure_ascii=False,
                indent=1,
                sort_keys=True,
            ),
            encoding="utf-8",
        )
        print(f"wrote recorded inputs to {args.dump}")

    days = extract_contributions(user_data)
    total, current, longest = compute_streaks(days)

    contribution_types = extract_contribution_types(user_data)
    builders = {
        "hero.svg": build_hero_svg,
        "stats.svg": lambda layout: build_stats_svg(user_data, total, current, longest, layout),
        "activity.svg": lambda layout: build_activity_svg(days, layout),
        "metrics.svg": lambda layout: build_metrics_svg(days, layout),
        "contribution-types.svg": lambda layout: build_contribution_types_svg(
            contribution_types, layout
        ),
        "monthly-activity.svg": lambda layout: build_monthly_activity_svg(days, layout),
        "top-languages.svg": lambda layout: build_top_languages_svg(langs, layout),
    }
    cards: dict[str, str] = {}
    for name, build in builders.items():
        cards.update(render_card_variants(name, build))

    projects_block: str | None = None
    if registry is not None:
        cards.update(
            render_card_variants(
                PROJECTS_SVG_NAME,
                lambda layout: build_projects_svg(registry, stars, layout),
            )
        )
        cards[LLMS_TXT_NAME] = build_llms_txt(registry)
        cards[PROFILE_JSON_NAME] = build_profile_json(registry)
        projects_block = build_projects_block(registry, stars)

    for name, content in cards.items():
        write_asset(out_root / name, content)

    if DRY_RUN:
        print("[dry-run] skip README refresh block")
    elif out_root != REPO_ROOT:
        print("recorded render: README left untouched")
    else:
        update_readme_refresh_block(days, projects_block)


if __name__ == "__main__":
    main()
