# Development notes

Repo hygiene, build pipeline, and the policies behind the profile README.
The rendered artifact is `README.md`; everything here is for whoever maintains it.

## Layout

| Path | What |
|---|---|
| `README.md` | The profile (rendered on github.com/NikitaBoyarkin). |
| `scripts/build_profile.py` | Generates `hero/stats/activity/metrics/contribution-types/monthly-activity/top-languages/projects.svg` **× 4 variants each** (light/dark × desktop/mobile), `llms.txt`, `profile.json`, and the README blocks (hero `<picture>`, activity cards, text version, "Last refreshed"). The All Projects block and both GEO files are derived from the projects registry, read from `NikitaBoyarkin.github.io` at `master` (`public/projects.json`). Card text is written as outlines via `scripts/svg_text.py`. |
| `scripts/svg_text.py` | Turns every `<text>` run into a `<path>` drawn from the bundled font, and keeps the original string in a `<metadata id='card-text'>` twin. Exposes `measure()` so the width guard uses the same shaping as the artifact. |
| `assets/fonts/` | Geist Regular/SemiBold/Bold/ExtraBold (SIL OFL, `OFL.txt` alongside). Build-time only: no font reaches a reader. |
| `fixtures/inputs.json` | A recorded GitHub payload: user data, languages, stars, registry. Feeds `--data` so the whole pipeline renders offline. |
| `llms.txt` | Generated compact LLM index: role, headline numbers, every project with its result and case-study URL. Text twin of the SVG cards. |
| `profile.json` | Generated JSON-LD (`Person` + two `ItemList`s) for AI search and ATS parsers. No timestamp: it changes only when the work does. |
| `scripts/preview.sh` | Renders `README.md` locally as GitHub-flavored markdown and opens it in the browser (`scripts/preview.sh`). |
| `tests/test_build_profile.py` | Pure-function tests for the generator (no network). |
| `tests/test_svg_text.py` | Outliner tests: outlines, anchoring, idempotency, and `measure()` vs the drawn path extent. |
| `tests/test_recorded_render.py` | Runs the real CLI from `fixtures/inputs.json` twice and proves the artifact set is complete, token-free and deterministic. |
| `.github/workflows/ci.yml` | Lint + tests, an offline recorded render, and liveness checks for the project links on every push/PR. |
| `.github/workflows/profile.yml` | Daily (04:23 UTC) asset refresh, including the "Recent notes" table (the old `update-notes.yml` was folded in here); also runs on changes to the generator. |
| `.github/workflows/snake.yml` | Daily contribution-snake refresh (third-party action; the only asset not built by `build_profile.py`). |

## Commands

```bash
uv sync --all-groups              # build deps (fonttools, uharfbuzz) + pytest, pytest-cov, ruff
uv run pytest                     # tests (no network; the recorded render shells out to itself)
uv run ruff check scripts tests   # lint
GH_USER=NikitaBoyarkin GH_TOKEN=$(gh auth token) uv run python scripts/build_profile.py --dry-run
GH_USER=NikitaBoyarkin GH_TOKEN=$(gh auth token) uv run python scripts/build_profile.py
GH_USER=NikitaBoyarkin uv run python scripts/build_profile.py --print-project-links  # one project/repo/case-study URL per line
uv run python scripts/build_profile.py --audit   # local artifact gate (no network)
uv run python scripts/build_profile.py --data fixtures/inputs.json --out /tmp/profile  # full render, no token
GH_TOKEN=... uv run python scripts/build_profile.py --dump /tmp/inputs.json          # record a run
scripts/preview.sh                # local README preview
```

`GH_USER` selects the GitHub login to render; it never falls back to the shell
`$USER` (which on macOS/Linux is the OS account, not the login). `GH_TOKEN` needs
`read:user`/`repo` scope for the GraphQL calls.

`--data` never writes the repository: it requires `--out`, renders the same 32
cards plus both GEO files from the recording, and leaves `README.md` alone. That
is how a pull request exercises the pipeline without a secret, and how a failed
scheduled run is replayed. `--dump` writes the payload `--data` reads.

## GEO surface (`llms.txt`, `profile.json`)

The cards are pixels to a crawler; before these two files existed, an AI search
index or an ATS reading this repo saw badge URLs and alt text and had nothing it
could quote. Both are generated from the same registry as the cards, so the count
in the prose, the count in the catalogue and the count in the machine layer cannot
drift apart.

- `llms.txt` — plain-text index: role, headline numbers, availability, then one
  bullet per project (`**title** — result (case-study URL)`) grouped by track in
  syllabus order, then the Volta appendix and contacts. English field preferred
  (`title_en`/`result_en`), falling back to the RU one exactly like the cards.
- `profile.json` — JSON-LD `@graph`: one `Person` (`sameAs` to GitHub, LinkedIn,
  Linktree, Telegram; `knowsAbout` the method list) plus an `ItemList` of portfolio
  works and one of Volta cases. No timestamp, so a rebuild is a no-op.

Both are written by `build_profile.py` only when the registry loads; a registry
outage leaves the old files in place rather than shipping a half-empty index.

## Audit gate (`--audit`)

One local, token-free command, wired into `ci.yml` and into `profile.yml`'s
validate step. It fails on:

| Check | Claim it binds |
|---|---|
| an asset referenced from `README.md` is missing on disk | "self-hosted" means present |
| a committed root `*.svg` no surface references | no orphan art left by a rename |
| a card variant (`-dark`, `-mobile`, `-mobile-dark`) missing on disk | a card never ships its light-desktop file alone |
| a committed variant no `<source>` offers | the fix is wired into the README, not just built |
| a card file that is not well-formed XML, or not a namespaced SVG | a damaged file cannot reach a reader as a broken image |
| a card that still carries `<text>`, or lost its `card-text` metadata twin | the card is outlined, so its geometry cannot depend on the reader's font |
| a `N projects` / `N Volta case studies` count written outside a generated block | a hand-written count cannot drift from the registry (README said 31 while the registry rendered 35) |
| every `metrics` variant over the 80 KB budget | the size budget in `docs/prd-v2.md` REQ-018 |
| the `<details>` text version disagreeing with the numbers rendered in `stats.svg` | the screen-reader restatement is not stale |
| a `**N projects**` / `**N Volta case studies**` claim in README prose not equal to the generated `llms.txt` count | the hand-written header cannot outrun the work |
| `profile.json` missing, unparsable, or its `ItemList` count off | the machine layer is present and agrees |
| `llms.txt` / `profile.json` absent | GEO surface cannot be silently deleted |

Link liveness stays a separate CI job (`--print-project-links` + HTTP) because it
needs the network; the audit is deterministic, so it can run on every PR.

## Coverage

`scripts/build_profile.py` is covered by `tests/test_build_profile.py` at **~90%**
(network fetch, `main()`, and the CLI path are intentionally not covered — tests
must stay offline). CI runs the same suite with `pytest --cov=scripts`.

## Asset / link pinning policy

- **Self-hosted cards** (`stats`, `activity`, `metrics`, `contribution-types`, `monthly-activity`, `top-languages`, `projects`, `hero`)
  are referenced from the repo's own `main` via `raw.githubusercontent.com` — no
  third-party render service, zero external requests at render time. Each ships as
  four files (light/dark × desktop/mobile), all committed here; see *Four variants
  per card* below.
- **Contribution snake** is committed to `main` and referenced from `main`.
- **Project covers** are referenced from the portfolio site
  (`nikitaboyarkin.github.io/images/*`), not copied here: the site owns the art, so
  a renamed or redrawn cover cannot leave a stale copy in this repo. GitHub proxies
  each one through camo, so the rendered profile still issues no third-party request.

## Palette

Two themes, one 3-token brand. 60 / 30 / 10 by area in each:

| Token | Light | Dark | Share | Role |
|---|---|---|---|---|
| `BG` / `SURFACE` | `#f8f2da` | `#0b0a1a` | 60% | card surface |
| `ACCENT` | `#fe4e02` | `#fe4e02` | 30% | primary data, actions (orange) |
| `TEXT_MAIN` | `#1400c3` | `#f8f2da` | 10% | text, highlights |

The two themes swap surfaces and ink: cream is the light background *and* the dark
text, deep blue is the light text *and* the dark background, and the orange accent
never moves. That keeps a profile row from flashing a cream band inside a dark
theme while still reading as the same three colours.

Both live in `PALETTES` in `scripts/build_profile.py`; builders read the active
tokens through `use_palette(...)`, which restores the previous set in `finally` so
a raise mid-card cannot leak a dark palette into the next file. Secondary tones
are **opacity on the three tokens** — `MUTED_OP`, `FAINT_OP`, `GHOST_OP` — and are
palette-scoped, because `0.14` of cream over a near-black field is a gridline
nobody can see. One deliberate exception is semantic and kept: GitHub linguist
colours in `top-languages.svg`.

## Card text is outlined, not typed

A card is an `<img>`, so it cannot load a font: every label was rendered in
whatever `"Segoe UI", Ubuntu, sans-serif` the reader had. The same string measured
349 px in Helvetica and 391 px in DejaVu Sans, and the mobile monthly title (a
360 px card) was clipped for anyone on Linux. `scripts/svg_text.py` therefore
converts each `<text>` run into a `<path>` at write time, shaped with the bundled
Geist (SIL OFL, `assets/fonts/`) through uharfbuzz so kerning and letter-spacing
are the same ones the guard measures.

Two consequences are deliberate:

- The original string survives in a `<metadata id='card-text'>` twin, because a
  number drawn as a path is no longer readable by `--audit`, which compares the
  cards against the README prose.
- `test_no_variant_puts_text_outside_its_own_box` measures every run — including
  `middle` and `end` anchored text, which the previous version skipped — with the
  same font, and requires 6 px of air inside the box. Widening a title now fails
  the suite instead of shipping a card that fits only on the author's machine.

Build dependencies (`fonttools`, `uharfbuzz`) are declared in `pyproject.toml`; a
machine without them fails the build with a message rather than writing cards that
render differently for every reader. Font files are excluded from the global
large-file guard in `large-file-guard.conf` — a subset would silently lose the
glyph the next label needs.

## Four variants per card, and why

GitHub serves a card as an `<img>`, so nothing inside the SVG can react to the
reader's theme or viewport — the CSS in it never sees the page. `<picture>` moves
that choice into the browser, which is the only place that knows both facts:

| File | Selected by |
|---|---|
| `<card>-mobile-dark.svg` | `(max-width: 600px) and (prefers-color-scheme: dark)` |
| `<card>-mobile.svg` | `(max-width: 600px)` |
| `<card>-dark.svg` | `(prefers-color-scheme: dark)` |
| `<card>.svg` | fallback `<img>` |

Source order is load-bearing — first match wins, so narrow+dark precedes narrow,
which precedes dark. The list lives in `CARD_VARIANTS` and drives the build, the
README markup (`card_picture_html`) and the audit gate together.

The mobile numbers the layout is built to: GitHub gives a phone README column
about 350 px. A desktop card is 495–800 px wide at 11–16 px type, so scaling it
into that column lands text at 4.8–7 px. Every mobile variant is re-composed to
**≤380 px wide at ≥11 px type** instead, and `test_mobile_variants_are_narrow_enough_and_still_legible`
holds both bounds.

Mobile keeps the same cards, not fewer: `stats` reflows 3×2 to 2×3, `projects`
wraps its legend to two rows, `metrics` keeps the whole year as smaller tiles plus
a less-to-more legend, and `monthly-activity` drops the per-bar number (a
three-digit label at a 27 px pitch collides with its neighbour) while the values
stay in the `<title>` tooltips. Only `metrics` changes height, because nothing
pins it in the README; `stats` keeps 195 px because its `<img>` does.

`hero` at phone width drops the pixel terminal entirely: a 3× glyph grid scaled to
360 px is texture, not a query. The code strip stays as a motif.

### Generated README blocks

The card markup is written by the generator, not by hand — 32 files and 32
`srcset` lines drift the moment one is edited. Three marker pairs carry it:

| Marker | Contents |
|---|---|
| `<!-- HERO:START/END -->` | the header banner `<picture>` |
| `<!-- CARDS:START/END -->` | the six activity cards, in `ACTIVITY_CARDS` order |
| `<!-- TEXT-VERSION:START/END -->` | the numbers as prose, from the same `days` |

`_replace_marker_block` swaps each one on every refresh and leaves the file
untouched when the markers are gone (so a hand-deleted marker does not silently
drop the section — the audit catches the missing text version instead).

## All Projects — tiered catalogue

The section is tiered. 35 equal-weight cards made the flagship indistinguishable
from the tail and put hundreds of shields badges on one screen, so `FEATURED_SLUGS` (six
curated cases, in authored order) render as full cards and everything else
collapses into a track-grouped text index. The section still carries every
project: `featured cards + index entries == registry count`, bound by
`test_every_project_appears_exactly_once_in_the_section`, and the
`**N projects**` claim is audited against `llms.txt` — inside the generated block
only; a hand-written count anywhere else fails `--audit`.

If a registry is missing some `FEATURED_SLUGS` (a renamed project, a test
fixture), the tier is topped up from the display order so the grid never shrinks
to a lone card.

### Featured cards

One raw-HTML `<table>`: two `<td width="50%" valign="top">` cards per row, padded
with an empty cell when the count is odd so the last row does not stretch.

A card is assembled from the registry alone, in this order:

| Slot | Source | Why |
|---|---|---|
| cover | `COVER_BY_SLUG` → `<site>/images/<file>`, linked to the case study | the site's own 1200×600 diagram, so the profile and the portfolio show the same picture of a project; a slug with no registered cover renders without an image instead of an `<img>` that 404s |
| eyebrow | `track` via `TRACK_PLAIN_LABELS` | a card stays readable out of context — quoted, screenshotted, in a search result |
| title | `title_en`, else `title` | text, not the cream wordmark image the catalogue used before: a heading a screen reader can read beats a branded chip, and the cover above it already carries the brand |
| result | `result_en`, else `result`, clamped at a clause boundary (`_clamp_note`) | one sentence per selected case: the outcome the case study defends. A card whose registry entry has no result renders no line — it never borrows the description |
| action badges | repo · **live star count** · demo · case study | raw `<a>`/`<img>`, because GitHub does not run the markdown parser inside a table cell; the star counter is shields' live endpoint, so it needs no rebuild; `flat-square` and a label-less counter keep all four on one line at half-column width; a private repo is not linked (its URL 404s) and gets a `repo-private` badge instead |
| stack badges | `tools`, capped at `TOOL_LIMIT` | flat-square brand badges, one row |

The description is never rendered. Six result lines are evidence; 29 of them would
rebuild the wall this layout removed. Covers, track labels, titles, results and
stacks all come from `public/projects.json`; nothing on a card is authored by hand.

### The tail grids

```markdown
<details>
<summary><b>📚 The other 29 projects</b></summary>

**Experiments (4 more)**

<table>  … the same <td> card as Selected work …  </table>

**Analytics (13 more)**
…
</details>
```

**One card grid per track** — the category is the grouping, so it is the heading
above a table shaped exactly like Selected work (`_project_card`): cover, track
eyebrow, title, result, action badges, stack. A single grid would leave the track
eyebrow alone to carry a grouping a reader scans for; a text table would be a
different visual language from the tier above it.

Cost, measured on 2027-01-02 (`grep -c img.shields.io README.md`): the tail
reinstates the shields badges — **310** occurrences in an **85 KB** README. That
is a deliberate owner decision (every table must look like Selected work), so do
not "optimise" it back to a text table without asking. The number moves with the
registry, so treat it as a measurement, not a budget.
`_tail_grids` pads an odd group with an empty cell, so each track's last row stays
a two-column row.

The Volta appendix stays a text list: its 23 sub-cases have no cover and no stack,
so the same card would be two thirds empty.

### Volta Neobank appendix

The 23 sub-cases are a text index too, one `<details>` lower: grouped by the
**layer** the case belongs to (`core → extended → market jobs → RAT v2 → causal`),
one line each with its result, then the code and case-study links. Their links
keep the `volta` UTM campaign rather than `featured`, so the appendix stays
separable in PostHog. The `<summary>` carries the flagship headline
(`VOLTA_HEADLINE`) so a collapsed section still states the outcome.

Keeping the grid here would have cost ~69 badge requests under a fold nobody
opens twice.

## UTM scheme

All outbound section links use one scheme:

```
?utm_source=github&utm_medium=profile_readme&utm_campaign=<section>
```

`<section>` is one of `header`, `featured`, `building`, `notes`, `connect`,
`volta`.

| Section | Links it covers |
|---|---|
| `header` | Portfolio / Links plates, the intro's "Start here" links and the KYC A/B line at the top |
| `featured` | the six featured cards and the text index under **All Projects** |
| `volta` | the collapsed Volta appendix (23 sub-cases) |
| `notes` | the RSS-generated "Recent notes" list — scheme applied by the `template` input in `update-notes.yml` |
| `building` | the "Currently building" line |
| `connect` | the contact plates at the bottom |

Catalogue and appendix links also carry **`utm_content=<project slug>`**, so
per-project clicks are separable without inventing a campaign per project. Both
are emitted by `scripts/build_profile.py` (`_utm`), which tags the site host
only — repo links (github.com) and the raw asset host stay untagged, and a link
that already carries `utm_campaign` is left alone.

No PII in UTMs. UTM is deliberately **not** applied to `rss.xml`: feed readers
re-fetch and re-share the URL, so a tag there manufactures campaign hits that
never happened. Aggregation runs on the portfolio site's PostHog — dashboard
06 "UTM-кампании" in `NikitaBoyarkin.github.io/monitoring/dashboards/`; the
redirect-service plan in REQ-027 (`docs/prd-v2.md`) stays deferred.

## CI self-loop protection

The daily asset job writes files and commits them, so it must never trigger
itself:

- `concurrency` with `cancel-in-progress: true` on every workflow.
- autogenerated commits carry `[skip ci]`.
- `profile.yml`'s `on.push.paths` does **not** include `**.svg`.
- `build_profile.py` writes idempotently: an asset is left untouched if only its
  rendered timestamp differs, so a no-op day produces at most the meaningful
  "Last refreshed" README commit.
- `enable_keepalive: false` on the RSS workflow (no dummy empty commits).
- `projects.svg` is committed by `profile.yml` alongside the other generated assets.
- A project-links liveness job runs `build_profile.py --print-project-links` and
  checks every URL the block renders — repo, case study, cover and demo — so a
  stale registry, a renamed cover or a dead link surfaces in CI instead of
  silently dropping out of the README.
