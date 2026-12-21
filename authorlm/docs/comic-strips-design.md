# Comic strips — design and operator reference

Built 2026-12-19 onward (`comic.py`, `comic_page.py`, strip editor on
`audio serve`). A comic series is an ordinary AuthorLM manuscript whose
root holds `series.toml`. Each strip is one `.md` file (one Doc tab).

Related: `illustration-placement-design.md` and the Illustrations section
of `.claude/skills/authorlm/SKILL.md` (panels are `[Illustration:]`
slots; cast plates live in `illustration_cast.md`). Module docstrings in
`comic.py` / `comic_page.py` are the source of truth for file shape and
API methods; this page is the map.

## 0. What it is

One production loop: anonymised exchange → drafted takes (+ independent
review) → pick a take → word-free panel art via `illus` → balloons
lettered by the strip editor → export PNGs → publish as a site PR.

**Not a book chapter.** Presence of `series.toml` marks the manuscript a
comic series (`comic.is_series`). The audiobook page lists series under
`comics` and opens them on the Strips editor (`#<ms>/comic[:<stem>]`),
not the chapter modes.

**Words are lettered by the tool, never by the image model.** Art is
drawn without dialogue; layout (balloon boxes, tails, which panels are
hidden) lives in `_illustrations/<stem>.comic.json` and never enters the
Doc. Rewording a line does not need a re-render.

## 1. Files

| Path | Role |
| :--- | :--- |
| `series.toml` | Mechanical settings (format, lettering, branding, export sizes, `[names]`, `[sources]`, `[engine]` / `[review]`, `[publish]`). Missing sections fall back to `DEFAULT_SERIES` in `comic.py`. |
| `series.md` | Optional brief in the author's words; the independent reviewer reads it. |
| `illustration_cast.md` | Character sheets (`\| cast-id:`), rendered and picked through `illus` like any book's cast. |
| `NNN-slug.md` | One strip: Exchange / Takes / Review / Post omit blocks, then the picked `[Strip]…[/Strip]`. |
| `_illustrations/<stem>.comic.json` | Layout + `hidden` panel keys. Written only by the editor (or `saveLayout` / hide / move helpers). |
| `_illustrations/<stem>-export-{row,stack,panel-N}.png` | Flattened export images the editor writes after the final check. |

A manuscript becomes a series by creating `series.toml` (and usually the
cast file) at its root, then registering it with `authorlm init` if it
is not already a manuscript. There is no separate `comic init` verb.

## 2. Strip file shape (abridged)

```text
# **#1 · Title**

[Omit: all]
## Exchange
topic: …
speakers:
- A: role …
A: line …
[/Omit]

[Omit: all]
## Take 1
casting: A = herdsman; …
Panel: what we see | cast: herdsman, padre
PADRE: May God soften your heart, my friend.
…
[/Omit]

[Omit: all]
## Review
… independent verdict; rewrite options become further takes …
[/Omit]

[Omit: all]
## Post
… caption / social text …
[/Omit]

[Strip: Title | number: 1]
[Illustration: what we see | cast: herdsman, padre]
![](_illustrations/….png)
PADRE: …
HERDSMAN (shout): …
caption: …
sfx: …
[/Strip]
```

Line kinds inside `[Strip]`: `NAME: text` (speech),
`NAME (thought|shout|whisper): text`, `caption: text`, `sfx: text`.
Takes use `Panel:` lines (not slots), so an unpicked take never renders.

**Hidden panels** stay in the file and appear dimmed in the editor; they
are omitted from export, alt text, checks' shown-panel counts, review
reading, and publish. Hidden keys travel with the layout file when
panels move.

## 3. Surfaces

- **Strip editor** (primary): `authorlm audio serve` → open a comic
  series → Strips. Long work (draft, render, comment, review) returns a
  job id; the page polls `jobs`. Balloon lettering and PNG export live
  only here.
- **HTTP**: `/api/comic` on the audiobook server (`comic_page.dispatch`).
- **CLI**: `authorlm comic …` calls the same dispatch with `inline=True`
  (waits for jobs). Balloons and the flattened export still need the
  page.

```bash
authorlm comic list -m <series>
authorlm comic new "Christ Is Risen" exchange.txt -m <series>
authorlm comic draft 001-christ-is-risen -m <series>   # writes takes + runs review
authorlm comic review 001-christ-is-risen -m <series>  # takes or strip
authorlm comic pick 001-christ-is-risen 1 -m <series>
authorlm comic render 001-christ-is-risen 1 -m <series> [--note …] [--count 2]
authorlm comic check 001-christ-is-risen -m <series> [--final]
authorlm comic publish 001-christ-is-risen -m <series>          # dry-run plan
authorlm comic publish 001-christ-is-risen -m <series> --live   # open the site PR
```

## 4. Flow (exchange → site)

1. **New strip** — `newStrip` / `comic new`: next `NNN-slug.md` from the
   title, Exchange omit block filled, file attached to the series' root
   style guide.
2. **Draft** — model writes two or three takes into omit blocks; every
   draft then runs an independent **review** (fresh context, no stake in
   the draft). Failed review leaves the takes and reports why; `review`
   retries. Review rewrite options become extra takes (`Take N · review: …`).
3. **Pick** — one take becomes the `[Strip]` block (`Panel:` →
   `[Illustration:]` slots).
4. **Edit** — lines, panel descriptions, move/hide/delete panels (with
   undo for delete), variants for a line, source tabs from other
   manuscripts (`[sources]` in `series.toml`, capped for the model).
5. **Art** — `render` / `pickArt` per panel via `illus.render_slot`;
   character sheets via `renderSheet` / `pickSheet` (optional import of
   an existing plate).
6. **Letter** — editor places balloons; layout saved beside the art.
7. **Check** — `check_strip`: `stop` blocks export; `warn` is the
   author's call (panel count, word budget, cast coverage, hate-speech /
   Prophet naming heuristics, verbatim private words from the exchange,
   identifiers).
8. **Export** — editor flattens row / stack / per-panel PNGs into
   `_illustrations/`; final check runs first; alt text is stored in
   image metadata (`authorlm:alt`).
9. **Publish** — copies exports into `series.toml` `[publish].site_repo`
   on branch `comic/<site_slug>-NNN`, writes
   `src/content/comics/<slug>-NNN.md`, opens a PR. Never merges.
   Declines when exports are missing, stale (strip or layout newer than
   the row PNG), or the final check still stops.

## 5. Constraints and pitfalls

- **Series gate.** Any `/api/comic` call on a manuscript without
  `series.toml` raises `LookupError`.
- **Engines.** Drafting/comments use `[engine]` in `series.toml` when
  set, else the comment engine. Review uses `[review]` when set, else
  the drafting engine; independence is the fresh context, not a
  required second vendor.
- **Sources.** `[sources]` lists tabs from other manuscripts for
  phrasing; missing manuscripts are dropped on save, unknown names
  error. Cap: 120 000 characters into model standing.
- **Stale export.** Editing the strip or layout after export sets
  `exportsStale`; publish refuses until export runs again.
- **CLI vs page.** `comic publish --live` can open the PR from the
  terminal once exports exist; producing those PNGs (lettered) is the
  editor's job.
- **Identifiers never ship.** Handles, phone-like numbers, and emails
  in dialogue or post are `stop` findings.
- **Tests.** `python3 tests/test_comic.py` — hermetic fake engine and
  renderer; no network or image spend.

## 6. Code map

| Piece | Owns |
| :--- | :--- |
| `comic.py` | Parse/write strip files, layout, hidden panels, `check_strip`, `alt_text`, series.toml helpers. Never imports gdocs or audiobook. |
| `comic_page.py` | `/api/comic` methods, jobs, draft/review/comment prompts, export PNG write, publish PR. Never imports gdocs. |
| `web/audiobook/src/Comic.tsx` | Strip editor UI (takes, art, balloons, hide/drag, export). |
| `audiobook.py` `comic_series` | Which manuscripts appear as comics on the served page. |
| `prompts/comic-*.md` | Draft, review, comment, variants protocols. |
