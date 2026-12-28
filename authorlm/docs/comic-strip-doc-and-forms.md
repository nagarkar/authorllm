# Comic strips — Doc round-trip and merge forms

Operator constraints for a strip file on the Doc road and on Merge forms
(built 2026-12-24 onward). The production loop (exchange → takes → art →
letter → publish) and the Strips editor live in `comic.py` /
`comic_page.py`; a fuller series design may land separately. This page
is the map for what breaks when a strip meets Google Docs or
`<<old>>{{new}}` forms.

Source of truth: module docstrings in `comic.py` (lines / forms),
`gdocs.strip_line_breaks`, `forms_page` (strip merge guards),
`comic_voices.py` (Short dialogue). Tests:
`tests/test_strip_doc_round_trip.py`, `tests/test_strip_forms.py`.

## 1. Doc round-trip (why hard breaks)

A strip's panels and balloons are separated by *single* newlines. Google's
markdown import treats a single newline as a space, so the first real
push (2026-12-24) collapsed each panel's picture tag and lines into one
paragraph and the export could not restore them.

**Push** (`gdocs.strip_line_breaks`, import bytes only):

- Turns a strip file's single newlines into hard breaks so each line
  stays its own line in the tab.
- Escapes a line markdown would open as a block (`## …`, list markers)
  so Exchange / Take omit blocks stay lines of text.
- Leaves blank lines (paragraph breaks between panels) alone.
- A paragraph that *opens* as a list stays a native Doc list: items
  remain list items; only a list item's wrapped continuation gets a hard
  break (and read-back drops that continuation indent).

**Pull / normalize:** hard breaks in a strip file become plain newlines
again (`normalize_markdown` + `is_strip_markdown`). Surgical pushes of
changed paragraphs pass `strip=True` even when the snippet lacks the
`[Strip: …]` opener.

Do not rebuild a strip tab to "fix" line joining while comments or
forms are open — use the ordinary push path.

## 2. Merge forms on balloon words

Filters, lenses and `revise stage` stage forms on a strip as on any
file, with these rules (`comic.py` "Merge forms on a comic strip's
lines"):

| Rule | Effect |
| :--- | :--- |
| Units are live line *words* | After `NAME (kind):`, inside `[Strip]`, panels not hidden. Never the speaker prefix, a panel tag, an embed line, or an Omit section. |
| One form per line | A line already carrying a form does not take another. |
| Line identity fixed | A landing must not add, drop, reorder, or change a line's speaker/kind (`shape_change`); merge stops (`strip`) before anything lands. |
| Tags in balloons refused | Words must not carry bracketed tags (`[Footnote:…]`, …). |
| Placement | Forms sit past embeds and emphasis; staging stops on moved lines, hidden panels, or renumbered lines. |

**Surfaces (same records):**

- Merge forms page (`/api/forms`) — cards name panel and speaker.
- Strip editor — `stripForms`, `ruleForm`, `mergeStrip` on `/api/comic`
  (`forms_page.strip_method`).

Layout (`_illustrations/<stem>.comic.json`) never enters the Doc; forms
never rewrite it. Rewording balloon text does not need a re-render.

## 3. YouTube Short dialogue (voices)

The Voices and music tab builds a Short from the lettered export
(`comic_voices.py`, `comic_youtube.py`):

- Spoken lines go as **one** ElevenLabs Text-to-Dialogue conversation in
  script order (each line answers the previous). Hear-a-line uses the
  same path.
- Sound mode: `[youtube] sound` = `voices+music` (default) | `voices` |
  `music` | `silent`. Music beds from `[youtube] music_dir`.
- A conversation is cached under `_audio/comic/` by voices and words in
  order; changing words or order re-voices the whole strip.
- `shortPreview` makes the video without uploading; Upload sends that
  same preview when current.

## 4. Operator pitfalls

- **Joined panels after pull** — almost always a push that did not run
  `strip_line_breaks` (wrong file type detection, or hand-edited import).
  Re-push the strip file; do not retype balloons in the Doc to split
  lines.
- **Merge stopped with `strip`** — the ruled wording would change a
  speaker or a panel's line list. Decline or edit the form so only
  balloon words change.
- **LGTM / Push on a strip chapter** — same as any file: every form must
  be ruled before Push merges; strip shape guards still apply inside
  that merge.
- **List in Exchange** — a list that opens a paragraph stays a Doc list;
  do not hard-break every item or read-back will nest them.

## 5. Code map (this slice)

| Piece | Owns |
| :--- | :--- |
| `gdocs.strip_line_breaks` | Strip → Doc hard breaks; list-aware. |
| `normalize.is_strip_markdown` / strip hard-break read-back | File → canonical newlines. |
| `comic.live_lines` / `shape_change` | Form units and merge refusals. |
| `forms_page._strip_change` / `strip_method` | Merge guard + strip editor API. |
| `comic_voices.conversation_tracks` | Short dialogue + panel cuts. |
