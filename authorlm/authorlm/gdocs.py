"""Google Docs bridge — markdown only, local files remain the system of
record.

`doc push <file>` uploads a manuscript file as a Google Doc (creating or
updating a linked Doc whose id lives in the manuscript metadata) and marks
it *checked out*: you're editing in Docs now. `doc pull <file>` exports the
Doc as markdown, runs the normalizer, writes the file, clears the checkout,
and collects — so transitions reflect real prose changes, not export churn.

The normalizer (`normalize.py`) is the load-bearing piece: it makes a no-op round trip
byte-stable (collect says "No changes"), which keeps observation noise and
the proposal attention gate quiet. It runs on push (canonicalizing the
local file first) and on pull (canonicalizing Google's export quirks:
backslash escapes, CRLF, NBSP, bullet markers, blank-line runs).

Scope: https://www.googleapis.com/auth/drive.file — this app only ever
sees files it created. OAuth token cached at ~/.authorlm/gdocs_token.json, or taken from
AUTHORLM_GDOCS_TOKEN when that file is absent (cloud sessions).

Decisions:
- A tab's anchor in the whole-Doc export is its opening heading (level and text), the split backs up over any epigraph paragraphs before it, and opening headings must be unique across tabs and must not recur as a heading in an earlier tab; the pull stops and names the pair otherwise. Why: first-paragraph anchors let a short dialogue line ("Yes.") steal the prior chapter's tail; a uniqueness gate over the whole export dropped tabs whose opener is echoed later. Enforced by: tests/test_anchor_split_and_holds.py::test_dialogue_line_is_not_an_anchor, tests/test_anchor_split_and_holds.py::test_epigraph_lands_in_its_own_tab, tests/test_anchor_split_and_holds.py::test_duplicate_opening_heading_stops_the_pull, tests/test_anchor_split_and_holds.py::test_opening_heading_inside_an_earlier_tab_stops_the_pull, tests/test_anchor_split_and_holds.py::test_tab_without_heading_stops_the_pull. (owner)
"""

from __future__ import annotations

import copy
import json
import os
import re
import weakref
from pathlib import Path
from typing import NamedTuple

from .db import Database, loads, now_iso
from . import form_grammar
from . import threads as threads_mod
from .illus import (ILLUS_DIR, PROMPTS_SUBDIR, capture_embeds,
                    join_prompt_embeds, reembed, snapshot_prompts,
                    split_prompt_embeds)
from .normalize import (DISPLAY_MATH, INLINE_MATH, clamp, flatten_whitespace,
                        is_strip_markdown, math_positions, normalize_markdown,
                        strip_dangling)
from .revisions import is_placeholder, iter_manuscript_paths, strip_embed_lines

SCOPES = ["https://www.googleapis.com/auth/drive.file"]
GDOC_MIME = "application/vnd.google-apps.document"
MARKDOWN_MIME = "text/markdown"


# ------------------------------------------------------- API retry (#440)

RETRY_TRIES = 6          # attempts in all, so five waits
RETRY_MAX_WAIT = 65.0    # seconds; outlasts the Docs per-minute write quota
_RETRY_STATUSES = {429, 500, 502, 503, 504}


def _sleep(seconds: float) -> None:  # seam for tests
    import time
    time.sleep(seconds)


def _execute(request, *, tries: int = RETRY_TRIES):
    """Run one Docs/Drive API request, retrying 429 and 5xx answers with
    exponential backoff and jitter (Retry-After wins when Google sends it).
    Every bridge `.execute()` goes through here; anything else raises."""
    import random
    from googleapiclient.errors import HttpError
    for attempt in range(tries):
        try:
            return request.execute()
        except HttpError as err:
            status = getattr(getattr(err, "resp", None), "status", None)
            try:
                status = int(status)
            except (TypeError, ValueError):
                status = None
            if status not in _RETRY_STATUSES or attempt == tries - 1:
                raise
            wait = min(RETRY_MAX_WAIT, 2.0 ** (attempt + 2)) * random.uniform(0.75, 1.0)
            header = None
            resp = getattr(err, "resp", None)
            if resp is not None and hasattr(resp, "get"):
                header = resp.get("retry-after") or resp.get("Retry-After")
            try:
                if header is not None:
                    wait = min(RETRY_MAX_WAIT, max(wait, float(header)))
            except ValueError:
                pass
            _sleep(wait)


# ------------------------------------------------- Doc import and export text

_FOOTNOTE_SYNTAX = re.compile(r"\[\^")


# The same spans as Google's exporter writes them since (at least)
# 2026-10: the `$` delimiters arrive backslash-escaped, which hides the
# span from DISPLAY_MATH and INLINE_MATH (#152). A price (`\$5 and \$10`) has
# no closing delimiter after a non-space and stays escaped.
_EXPORT_DISPLAY_MATH = re.compile(r"\\\$\\\$(.+?)\\\$\\\$", re.DOTALL)
_EXPORT_INLINE_MATH = re.compile(
    r"(?<![\\$])\\\$(?![\s$])((?:\\.|[^$\\\n])+?)(?<!\s)\\\$(?![\d$])")
_ANY_EXPORT_MATH = re.compile(
    f"(?s:{_EXPORT_DISPLAY_MATH.pattern})|(?s:{DISPLAY_MATH.pattern})"
    f"|{_EXPORT_INLINE_MATH.pattern}|{INLINE_MATH.pattern}")
# Inside math the exporter's escapes are all undone — normalize._ESCAPE's set and
# the `$` of an escaped delimiter or a TeX `\$`.
_EXPORT_ESCAPE_IN_MATH = re.compile(r"\\(.)", re.DOTALL)
_MATH_ESCAPED = set("\\`*_{}[]()#+-.!<>~|=:$")


def map_math(text: str, fn) -> str:
    """fn over the inside of every math span, delimiters excluded."""
    text = DISPLAY_MATH.sub(lambda m: "$$" + fn(m.group(1)) + "$$", text)
    return INLINE_MATH.sub(lambda m: "$" + fn(m.group(1)) + "$", text)


_MATH_ACTIVE = set("*_<>~|#[]`")

# Inline emphasis the markdown importer renders INTO FORMATTING: the
# asterisks and underscores are gone from the Doc's text runs. Order
# matters — the double forms first, so `**x**` is not read as two
# italic markers around a bare `*`.
_EMPHASIS = (
    re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*", re.DOTALL),
    re.compile(r"__(?=\S)(.+?)(?<=\S)__", re.DOTALL),
    re.compile(r"(?<![\w*\\])\*(?=\S)(.+?)(?<=\S)\*(?![\w*])", re.DOTALL),
    re.compile(r"(?<![\w_\\])_(?=\S)(.+?)(?<=\S)_(?![\w_])", re.DOTALL),
)


_EMPHASIS_ANY = re.compile(
    r"\*\*(?=\S)(?P<b>.+?)(?<=\S)\*\*"
    r"|__(?=\S)(?P<b2>.+?)(?<=\S)__"
    r"|(?<![\w*\\])\*(?=\S)(?P<i>.+?)(?<=\S)\*(?![\w*])"
    r"|(?<![\w_\\])_(?=\S)(?P<i2>.+?)(?<=\S)_(?![\w_])", re.DOTALL)


HARD_BREAK_CHAR = chr(11)   # U+000B: a line break inside a Doc paragraph


def render_emphasis(markdown: str) -> tuple[str, list[tuple[int, int, dict]]]:
    r"""(text as the Doc holds it, [(start16, end16, textStyle)]) for a
    markdown span: the emphasis markers dropped and, for each run they
    marked, the style the importer would have given it — so a writer can
    insert the text and apply the runs, and the tab shows italics where
    the markdown had `*…*` rather than the asterisks themselves. One
    level of nesting (`**a *b* c**`) is honoured. Math spans are
    literal text throughout: escaped for the importer, shown as TeX,
    never emphasis."""
    # A verse stanza's hard line breaks (backslash-newline, the canonical
    # form since verse-and-cast-design.md section 2) are held by the Doc
    # as line-break characters (U+000B) inside one paragraph: the text
    # Google's importer produces, and what its markdown export gives back
    # as two trailing spaces. Map them here so the locator and the writer
    # both see the tab's own text (found 2026-09-27, first lens push on a
    # verse file: five of nine forms "old text not found verbatim").
    markdown = markdown.replace("\\\n", HARD_BREAK_CHAR)
    out: list[str] = []
    styles: list[tuple[int, int, dict]] = []
    length16 = 0

    def emit(text: str) -> None:
        nonlocal length16
        out.append(text)
        length16 += _utf16_len(text)

    def walk(text: str) -> None:
        pos = 0
        for m in _EMPHASIS_ANY.finditer(text):
            emit(text[pos:m.start()])
            inner = m.group("b") or m.group("b2") or m.group("i") or m.group("i2")
            style = ({"bold": True} if m.group("b") or m.group("b2")
                     else {"italic": True})
            start = length16
            walk(inner)
            styles.append((start, length16, style))
            pos = m.end()
        emit(text[pos:])

    pos = 0
    for m in re.finditer(DISPLAY_MATH.pattern + "|" + INLINE_MATH.pattern,
                         markdown, re.DOTALL):
        walk(markdown[pos:m.start()])
        emit(m.group(0))
        pos = m.end()
    walk(markdown[pos:])
    return "".join(out), styles


_HEADING_MARK = re.compile(r"^#{1,6}\s+")
_INLINE_LINK = re.compile(r"\[(?!\^)([^\]\n]+)\]\([^)\s]+\)")


def tab_anchor_text(paragraph: str) -> str:
    """What the tab holds for a paragraph used as an insertion ANCHOR:
    the rendered text (emphasis dropped, hard breaks as line-break
    characters) with a heading's `## ` marker gone too — the importer
    turns the marker into a paragraph style, and a judgment tag planted
    after a poem's title anchors on the title (found 2026-09-27). An inline
    link gives its text: the export writes a bare URL as `[url](url)`, while
    the tab's text runs hold only the text."""
    text = _INLINE_LINK.sub(r"\1", rendered_text(paragraph).strip())
    return _HEADING_MARK.sub("", text)


def rendered_text(markdown: str) -> str:
    r"""What the Doc's TEXT RUNS hold for a markdown span.

    `push_doc` hands the essay to Google's markdown importer, which
    renders `*prohairesis*` as italic "prohairesis": the emphasis lives
    in textStyle, and the asterisks are not in the text. A surgical
    write that searches the tab for the paragraph's raw markdown
    therefore never finds a paragraph carrying inline emphasis — the
    Connections essays, which italicize every borrowed term, could not
    take a single pending form (found 2026-09-06, first interlocutor
    beat: five of six forms "old text not found verbatim in the tab").

    This is the map from markdown to that text: emphasis markers
    dropped, everything else verbatim. Math is opaque (escaped for the
    importer, shown as TeX) and footnote syntax is escaped to literal
    brackets, so both keep their bytes. The markdown EXPORT is the
    inverse map, and it is what the resolve reads, which is why the
    record keeps the markdown and only the LOCATOR looks at this."""
    return render_emphasis(markdown)[0]


def escape_math(markdown: str) -> str:
    r"""Math spans for Google's markdown importer, which consumes one
    backslash escape from every punctuation character it meets: a `\\`
    row break, `\{`, `\|`, `\,` all lose their backslash, and bare `_`,
    `*`, `<` can read as emphasis or HTML. Doubling every backslash and
    escaping the markdown-active characters hands back exactly what was
    sent (measured 2026-09-02). Apply ONLY to bytes handed to the
    importer, exactly like escape_footnotes; the tab shows the TeX."""
    def esc(body: str) -> str:
        return "".join("\\\\" if c == "\\" else
                       "\\" + c if c in _MATH_ACTIVE else c for c in body)
    return map_math(markdown, esc)


def unescape_export_math(markdown: str) -> str:
    r"""Docs-export backslash escapes inside math spans — `\\frac` →
    `\frac`, `\_` → `_`, `\=` → `=` (a real TeX accent, which would
    corrupt every equation with an equals sign). Pull-side only:
    normalize_markdown leaves math alone because on a local file every
    backslash is TeX. Escaped delimiters (`\$…\$`, `\$\$…\$\$`) are
    unescaped with the rest so the spans are found at all (#152), and
    spans are found per reading of any pending form (see normalize._FORM)."""
    inside: set[int] = set()
    for span in math_positions(markdown, _ANY_EXPORT_MATH):
        inside.update(span)

    def one(m: re.Match) -> str:
        at = m.start()
        if (at in inside and at + 1 in inside
                and m.group(1) in _MATH_ESCAPED):
            return m.group(1)
        return m.group(0)
    return _EXPORT_ESCAPE_IN_MATH.sub(one, markdown)


def separate_tag_lines(markdown: str) -> str:
    """Stacked tag lines with a blank line between each, for bytes handed
    to a markdown import: Google reads a soft break as a space, so
    consecutive `[…]` tag lines would land as one space-joined paragraph
    a later export cannot split (picture-story.md, 2026-10-25). Apply
    ONLY to import bytes, never to the hashed or local text."""
    lines = markdown.split("\n")
    out: list[str] = []
    for i, line in enumerate(lines):
        if (i and _TAG_LINE.match(line) and _TAG_LINE.match(lines[i - 1])):
            out.append("")
        out.append(line)
    return "\n".join(out)


# A line that markdown would open a block with (a heading, a list item, a
# quote, a table row): in a strip file it is a plain line of the file, so
# its first mark is escaped on import.
_LIST_LINE = re.compile(r"^[ \t]*(?:[-*+]|\d+[.)])[ \t]")
_BLOCK_OPENER = re.compile(r"^([ \t]*)([#>|+*=-]|\d+(?=[.)]))")


def strip_line_breaks(markdown: str, strip: bool | None = None) -> str:
    """A comic strip file's single line breaks as hard breaks, for bytes
    handed to a markdown import. Google reads a single newline as a space,
    so a panel's picture tag and its lines landed as one paragraph and no
    export could give them back (Herdsman, 2026-12-24). As hard breaks each
    stays its own line in the tab; the export gives them back as hard
    breaks, which `normalize_markdown` reads as newlines again in a strip
    file. A line markdown would read as a block (`## Exchange`, `- A: …`)
    has its first mark escaped, so it stays a line of text; the export's
    escapes are taken off by the normalizer as always. Blank lines (the
    paragraph breaks between panels and sections) are left as they are.
    Any other file is returned unchanged; `strip=True` says the bytes
    are part of a strip file (a surgical push's changed paragraphs, which
    need not hold the `[Strip: …]` line). Apply ONLY to import bytes."""
    if not (strip if strip is not None else is_strip_markdown(markdown)):
        return markdown
    lines = markdown.split("\n")
    out: list[str] = []
    native_list = False
    for i, line in enumerate(lines):
        if not (i and line.strip() and lines[i - 1].strip()):
            # A paragraph that opens with a list item is a list in the
            # Doc: its items stay native list items, since a hard break
            # would make each a continuation of the first, which the
            # export gives back indented, as a nested list.
            native_list = bool(_LIST_LINE.match(line))
            out.append(line)
            continue
        if native_list and _LIST_LINE.match(line):
            out.append(line)
            continue
        if native_list:
            # Any other line in a list is its item's continuation: a hard
            # break inside the item's paragraph, which Google exports
            # indented and `normalize_markdown` reads back unindented. The
            # list goes on: a later item stays a native item.
            out[-1] += "\\"
            out.append(line.lstrip(" \t"))
            continue
        out[-1] += "\\"
        line = _BLOCK_OPENER.sub(
            lambda m: m.group(1) + (m.group(2) + "\\" if m.group(2)[0].isdigit()
                                    else "\\" + m.group(2)), line, count=1)
        out.append(line)
    return "\n".join(out)


def escape_footnotes(markdown: str) -> str:
    """Pandoc footnote syntax — [^X1] references and [^X1]: definitions —
    must reach the Doc as LITERAL text, matching the manuscript convention
    the author reads in the tabs. Google's markdown importer consumes the
    syntax, and the tab transplant then drops whatever it made of it
    (it-e63eabd58b11: every footnote silently lost on push). A
    backslash-escaped bracket imports as a literal bracket, and
    normalize_markdown's _ESCAPE strips the backslash on export, so the
    push→pull round trip stays byte-clean against the unescaped hash.
    Apply ONLY to bytes handed to a markdown import, never to the text
    that is hashed or written locally."""
    return _FOOTNOTE_SYNTAX.sub(r"\\[^", markdown)


# ------------------------------------------------------------------- auth

# The token file's contents, for a session that cannot hold the file (a
# cloud session: the secret arrives as a variable, and a credential must
# not be written to disk there). Read only when the file is absent.
TOKEN_ENV = "AUTHORLM_GDOCS_TOKEN"


def get_credentials(config: dict, workspace: str | None = None,
                    interactive: bool = True):
    """Cached-token OAuth (installed-app flow). With interactive=True the
    first call opens a consent browser; with interactive=False a missing or
    invalid token raises instead — scripts, probes, and agent-driven calls
    must never be able to pop a consent window as a side effect."""
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    base = Path(workspace).resolve() if workspace else Path.home()
    token_path = base / ".authorlm" / "gdocs_token.json"
    creds = None
    from_env = False
    if token_path.exists():
        creds = Credentials.from_authorized_user_file(str(token_path), SCOPES)
    elif os.environ.get(TOKEN_ENV):
        # A cloud session: the token arrives as a secret variable and
        # nothing may write a credential to disk there, so it stays in
        # memory. Its refresh token renews the access token headlessly.
        try:
            creds = Credentials.from_authorized_user_info(
                json.loads(os.environ[TOKEN_ENV]), SCOPES)
        except (ValueError, KeyError) as err:
            raise ValueError(f"{TOKEN_ENV} is not a Google token JSON: {err}")
        from_env = True
    if creds and creds.expired and creds.refresh_token:
        from google.auth.exceptions import RefreshError

        try:
            creds.refresh(Request())
            if not from_env:
                token_path.write_text(creds.to_json())
                os.chmod(token_path, 0o600)
        except RefreshError:
            # Token expired or revoked upstream: fall through to the clean
            # non-interactive error, or to the consent flow under 'doc auth'
            # — never a raw traceback.
            creds = None
    if not creds or not creds.valid:
        if not interactive:
            raise ValueError(
                "no valid Google token and interactive consent is disabled — "
                f"run 'authorlm doc auth' first, or set {TOKEN_ENV} to the "
                "token file's contents where no browser can open"
            )
        client_secret = config.get("gdocs", {}).get("client_secret")
        if not client_secret or not Path(client_secret).exists():
            raise ValueError(
                "Google OAuth is not configured. Add to config.toml:\n"
                "  [gdocs]\n"
                '  client_secret = "/path/to/client_secret_….json"'
            )
        from google_auth_oauthlib.flow import InstalledAppFlow

        flow = InstalledAppFlow.from_client_secrets_file(client_secret, SCOPES)
        creds = flow.run_local_server(port=0)
        token_path.parent.mkdir(parents=True, exist_ok=True)
        token_path.write_text(creds.to_json())
        os.chmod(token_path, 0o600)
    return creds


def transplant_requests(doc: dict, tab_id: str) -> list[dict]:
    """Convert an imported Doc (documents.get JSON) into batchUpdate
    requests that rebuild the same content inside `tab_id` of another
    document.

    This is the push-to-tab pipeline's core: markdown → (Drive import, so
    Google owns md→Doc conversion) → temp-doc JSON → these requests →
    target tab. Handles what the manuscripts use — headings, bold, italic,
    underline, links, and list bullets; anything else inserts as plain
    text rather than failing."""
    def numbered(list_id: str | None) -> bool:
        glyph = (doc.get("lists", {}).get(list_id or "", {})
                 .get("listProperties", {}).get("nestingLevels", [{}])[0]
                 .get("glyphType", ""))
        return glyph in ("DECIMAL", "ALPHA", "ROMAN", "UPPER_ALPHA",
                         "UPPER_ROMAN")

    requests: list[dict] = []
    cursor = 1  # tab bodies start at index 1

    def reset_style(start: int, end: int) -> dict:
        return {"updateTextStyle": {
            "range": {"tabId": tab_id,
                      "startIndex": start, "endIndex": end},
            "textStyle": {"bold": False, "italic": False,
                          "underline": False},
            "fields": "bold,italic,underline"}}

    def run_style_requests(start: int, runs: list, limit: int) -> list[dict]:
        out: list[dict] = []
        offset = start
        for run_text, text_style in runs:
            end = min(offset + len(run_text), limit)
            fields = {k: True for k in ("bold", "italic", "underline")
                      if text_style.get(k)}
            link = text_style.get("link", {}).get("url")
            payload: dict = dict(fields)
            if link:
                payload["link"] = {"url": link}
            if payload and run_text.strip() and end > offset:
                out.append({"updateTextStyle": {
                    "range": {"tabId": tab_id, "startIndex": offset,
                              "endIndex": end},
                    "textStyle": payload,
                    "fields": ",".join(sorted(payload))}})
            offset += len(run_text)
        return out

    for element in doc.get("body", {}).get("content", []):
        table = element.get("table")
        if table:
            # A markdown pipe table imports as a Docs table. It is rebuilt
            # with insertTable and the cells filled afterwards (it-08b8b0a0c737:
            # the pronunciation dictionary never reached its tab). Index
            # arithmetic, measured on a Drive-imported table: insertTable
            # puts a newline at `index` and the table at index + 1; the
            # table costs 2 (start and end), each row 1, each cell 1 plus its paragraph
            # (a lone newline while empty). Cell texts are inserted from
            # the LAST cell backwards so every precomputed index stays
            # valid; the cursor then advances by the empty layout plus
            # every character inserted.
            rows = table.get("tableRows", [])
            ncols = max((len(r.get("tableCells", [])) for r in rows),
                        default=0)
            nrows = len(rows)
            if not nrows or not ncols:
                continue
            requests.append({"insertTable": {
                "rows": nrows, "columns": ncols,
                "location": {"tabId": tab_id, "index": cursor}}})
            table_start = cursor + 1
            cells: list[tuple[int, str, list]] = []
            for r, row in enumerate(rows):
                row_start = table_start + 1 + r * (1 + 2 * ncols)
                for c, cell in enumerate(row.get("tableCells", [])):
                    para_index = row_start + 1 + c * 2 + 1
                    runs = [(e["textRun"].get("content", ""),
                             e["textRun"].get("textStyle", {}))
                            for block in cell.get("content", [])
                            if "paragraph" in block
                            for e in block["paragraph"].get("elements", [])
                            if "textRun" in e]
                    text = "".join(t for t, _ in runs)
                    if text.endswith("\n"):
                        text = text[:-1]  # the cell's own paragraph ends it
                    cells.append((para_index, text, runs))
            inserted = 0
            for para_index, text, runs in reversed(cells):
                if not text:
                    continue
                requests.append({"insertText": {
                    "location": {"tabId": tab_id, "index": para_index},
                    "text": text}})
                end = para_index + len(text)
                requests.append(reset_style(para_index, end))
                requests += run_style_requests(para_index, runs, end)
                inserted += len(text)
            # newline before the table (1) + table start and end markers (2)
            # + rows and cells + every character inserted into the cells.
            cursor += 3 + nrows * (1 + 2 * ncols) + inserted
            continue
        paragraph = element.get("paragraph")
        if not paragraph:
            continue  # section breaks: not manuscript territory
        style = paragraph.get("paragraphStyle", {}).get(
            "namedStyleType", "NORMAL_TEXT")
        runs = [(e["textRun"].get("content", ""),
                 e["textRun"].get("textStyle", {}))
                for e in paragraph.get("elements", []) if "textRun" in e]
        text = "".join(t for t, _ in runs)
        # A rule paragraph carries a horizontalRule element plus a bare
        # newline run — the rule wins. A literal --- paragraph exports back
        # to a markdown rule (the Docs API has no insert-rule request).
        # Inserted text INHERITS the character style at the insertion point,
        # and deleteContentRange leaves the tab's residual paragraph carrying
        # the OLD content's style — an epigraph italicized once in the Doc UI
        # re-italicized an entire essay on every subsequent push. Every
        # insertion is therefore followed by an explicit style reset; the
        # temp doc's true run styles are applied after.
        if any("horizontalRule" in e for e in paragraph.get("elements", [])):
            requests.append({"insertText": {
                "location": {"tabId": tab_id, "index": cursor},
                "text": "---\n"}})
            requests.append(reset_style(cursor, cursor + 4))
            cursor += 4
            continue
        if not text.strip():
            # Markdown's blank separator lines import as bare-newline
            # paragraphs; transplanting them doubles the Doc's paragraph
            # spacing (it-69b61b6d7fa2). Paragraph breaks survive without
            # them — every prose paragraph ends with its own newline —
            # and the exporter re-inserts blank separators on pull.
            continue
        start = cursor
        requests.append({"insertText": {
            "location": {"tabId": tab_id, "index": start}, "text": text}})
        cursor += len(text)
        requests.append(reset_style(start, cursor))
        # Paragraph style is set EXPLICITLY for every paragraph, prose
        # included: inserted paragraphs inherit the residual paragraph's
        # style after deleteContentRange (the paragraph-level twin of the
        # italic snowball above), so a tab that ended on a heading turned
        # every pushed prose paragraph into H1 (it-641d1aa4e3c0).
        requests.append({"updateParagraphStyle": {
            "range": {"tabId": tab_id,
                      "startIndex": start, "endIndex": cursor},
            "paragraphStyle": {"namedStyleType": style},
            "fields": "namedStyleType"}})
        requests += run_style_requests(start, runs, cursor)
        if paragraph.get("bullet"):
            preset = ("NUMBERED_DECIMAL_ALPHA_ROMAN"
                      if numbered(paragraph["bullet"].get("listId"))
                      else "BULLET_DISC_CIRCLE_SQUARE")
            requests.append({"createParagraphBullets": {
                "range": {"tabId": tab_id,
                          "startIndex": start, "endIndex": cursor - 1},
                "bulletPreset": preset}})
    return requests


# ---------------------------------------------------------------- comments
#
# Doc comments are author reactions — evidence to ingest, never Doc state
# to preserve (push rebuilds a tab wholesale, so anchors die on every round
# trip). Pull harvests all open comments by default and stores new ones
# verbatim, but never resolves them: each stays open in the Doc as a margin
# thread (a working conversation) until the author resolves it or a thread
# verdict closes it. resolve_comments_with_receipt() remains available but
# pull does not call it.
# No addressing prefix is required — filtering, if ever needed, keys on the
# comment's author identity, not a textual convention.

COMMENT_RECEIPT = ("Ingested into AuthorLM as review evidence — {date}. "
                   "— authorlm")


def fetch_open_comments(service, doc_id: str) -> list[dict]:
    """All open (unresolved) comments on the master Doc, oldest first.
    comments.list is file-level — the master Doc is one Drive file — so
    tab/essay attribution happens later, by quote matching."""
    comments, token = [], None
    while True:
        resp = _execute(service.comments().list(
            fileId=doc_id, pageToken=token, includeDeleted=False,
            pageSize=100,  # Drive's most; its default of 20 took 8 pages
            fields="nextPageToken,comments(id,content,quotedFileContent,"
                   "resolved,author(displayName),createdTime,"
                   "replies(id,content,author(displayName)))",
        ))
        # Drive entity-encodes quoted text and comment bodies (&#39;
        # for an apostrophe): unescape at the boundary so attribution
        # matches the manuscript and evidence stores the author's actual
        # characters (it-49edf0c323d1).
        import html as _html

        for c in resp.get("comments", []):
            if c.get("resolved"):
                continue
            if c.get("quotedFileContent", {}).get("value"):
                c["quotedFileContent"]["value"] = _html.unescape(
                    c["quotedFileContent"]["value"])
            if c.get("content"):
                c["content"] = _html.unescape(c["content"])
            for reply in c.get("replies", []):
                if reply.get("content"):
                    reply["content"] = _html.unescape(reply["content"])
            comments.append(c)
        token = resp.get("nextPageToken")
        if not token:
            return sorted(comments, key=lambda c: c.get("createdTime", ""))


class Margin:
    """The Doc's open comments, read at most once for one verb: a push
    asked three times (the rebuild check, the anchor hold, the table
    check), at eight pages each, 2026-10-30. A failed read is kept as
    failed, so each asker still takes its own safe side."""

    def __init__(self, service, doc_id: str | None):
        self.service, self.doc_id = service, doc_id
        self._got: list[dict] | None = None
        self._err: Exception | None = None

    def comments(self) -> list[dict]:
        if self._got is None and self._err is None:
            try:
                self._got = fetch_open_comments(self.service, self.doc_id)
            except Exception as err:  # noqa: BLE001 — re-raised per asker
                self._err = err
        if self._err is not None:
            raise self._err
        return self._got


def _open_comments(service, doc_id: str, margin: "Margin | None"
                   ) -> list[dict]:
    """The open comments, through `margin` when the verb holds one."""
    if margin is not None and margin.doc_id == doc_id:
        return margin.comments()
    return fetch_open_comments(service, doc_id)


def _flat_prose(text: str) -> str:
    """`flatten_whitespace` with the emphasis markers gone: a Doc comment quotes the
    rendered text (*religare* comes back as religare), so the anchor is
    matched on the words alone (2026-10-26, a comment on read-again.md
    that went unattributed for one pair of asterisks)."""
    return flatten_whitespace(re.sub(r"[*_]", "", text))


def locate_quote(files: dict[str, str],
                 quoted: str) -> tuple[str | None, str | None]:
    """(relpath, nearest heading) for a comment's anchor text, matched with
    normalized whitespace against the local files. Missing or ambiguous
    (multiple files match) → (None, None): stored unattributed, never
    guessed."""
    from .revisions import _nearest_heading, _paragraphs

    needle = _flat_prose(quoted)
    if not needle:
        return None, None
    hits = [rel for rel, text in files.items() if needle in _flat_prose(text)]
    if len(hits) != 1:
        return None, None
    relpath = hits[0]
    paragraphs = _paragraphs(files[relpath])
    # A quote can span paragraphs; fall back to its head for the index.
    index = next(
        (i for i, p in enumerate(paragraphs) if needle in _flat_prose(p)),
        next((i for i, p in enumerate(paragraphs)
              if needle[:40] in _flat_prose(p)), len(paragraphs) - 1),
    )
    return relpath, _nearest_heading(paragraphs, index)


def still_open_comments(db: Database, manuscript: dict,
                        open_comments: list[dict], fresh: list[dict],
                        files: dict[str, str]) -> list[dict]:
    """The open comments a pull has shown before and that carry no margin
    thread, projected like `ingest_comments`; the location says
    "(anchor text gone)" when the quote is in no file."""
    from . import threads as threads_mod

    fresh_ids = {c["id"] for c in fresh}
    out = []
    for c in open_comments:
        if c["id"] in fresh_ids or threads_mod.get_thread(
                db, manuscript["id"], c["id"]) is not None:
            continue
        quoted = (c.get("quotedFileContent") or {}).get("value") or ""
        rel, heading = locate_quote(files, quoted)
        out.append({
            "comment_id": c["id"],
            "location": (f"{rel}#{heading}" if rel and heading else rel)
                        or "(anchor text gone)",
            "quote": clamp(quoted), "content": c.get("content", "")})
    return out


def ingest_comments(db: Database, manuscript: dict, comments: list[dict],
                    files: dict[str, str]) -> list[dict]:
    """Store open Doc comments as doc_comments rows (dedupe by comment id —
    a re-pull after a failed resolve must not double-ingest). Returns the
    compact projection for the pull report: the anchor quote clamped, the
    author's comment VERBATIM (clamp the quote, never the comment)."""
    from .db import ko_fields

    seen = {r["comment_id"] for r in db.all(
        "SELECT comment_id FROM doc_comments WHERE manuscript_id = ?",
        (manuscript["id"],))}
    unplaced = {r["comment_id"] for r in db.all(
        "SELECT comment_id FROM doc_comments WHERE manuscript_id = ? "
        "AND (file IS NULL OR file = '') AND state = 'ingested'",
        (manuscript["id"],))}
    out = []
    for c in comments:
        quoted = (c.get("quotedFileContent") or {}).get("value") or ""
        relpath, heading = locate_quote(files, quoted)
        location = f"{relpath}#{heading}" if relpath and heading else relpath
        if c["id"] in unplaced and relpath:
            # Attributed on a later pull (the file changed, or the matcher
            # improved): the row is placed, never duplicated.
            row_id = db.one(
                "SELECT id FROM doc_comments WHERE manuscript_id = ? "
                "AND comment_id = ?", (manuscript["id"], c["id"]))["id"]
            db.update("doc_comments", row_id,
                      {"file": relpath, "location": location})
        if c["id"] not in seen:
            row = ko_fields("dc")
            row.update(
                manuscript_id=manuscript["id"], comment_id=c["id"],
                file=relpath, location=location, quoted=quoted,
                content=c.get("content", ""),
                author=(c.get("author") or {}).get("displayName"),
                comment_created=c.get("createdTime"),
                replies=json.dumps(
                    [r.get("content", "") for r in c.get("replies", [])]),
                state="ingested",
            )
            db.insert("doc_comments", row)
            seen.add(c["id"])
        entry = {
            "comment_id": c["id"],
            "location": location or "(unattributed)",
            "quote": clamp(quoted),
            "content": c.get("content", ""),
            "file": relpath,
        }
        if relpath:
            from . import summaries as sums
            try:
                entry["context"] = sums.comment_context(
                    db, manuscript, relpath, files[relpath], quoted,
                    _flat_prose)
            except Exception:  # context is a convenience; never break a pull
                entry["context"] = None
        out.append(entry)
    return out


def resolve_comments_with_receipt(db: Database, service, doc_id: str,
                                  manuscript_id: str,
                                  comment_ids: list[str]) -> int:
    """Resolve ingested comments in the Doc with a receipt reply — never
    delete (irreversible destruction of the author's words if ingestion
    ever has a bug). A failed resolve is re-offered on the next pull."""
    import sys

    from .db import now_iso

    receipt = COMMENT_RECEIPT.format(date=now_iso()[:10])
    resolved = 0
    for comment_id in comment_ids:
        try:
            _execute(service.replies().create(
                fileId=doc_id, commentId=comment_id,
                body={"action": "resolve", "content": receipt},
                fields="id",
            ))
        except Exception as err:
            print(f"warning: could not resolve comment {comment_id} ({err});"
                  " it will be re-offered on the next pull.", file=sys.stderr)
            continue
        row = db.one(
            "SELECT id FROM doc_comments "
            "WHERE manuscript_id = ? AND comment_id = ?",
            (manuscript_id, comment_id),
        )
        if row:
            db.update("doc_comments", row["id"], {"state": "resolved"})
        resolved += 1
    return resolved


# Sockets to Google must never wait forever: a stalled connection with
# no timeout froze `authorlm shell` at start (reconcile's status call
# blocked in poll() indefinitely, 2026-08-10). googleapiclient's
# httplib2 transport takes its timeout at construction; AuthorizedHttp
# wraps it with the credentials the same way build() would.
HTTP_TIMEOUT_SECONDS = 60


def _authorized_http(config: dict, workspace: str | None,
                     interactive: bool):
    import httplib2
    from google_auth_httplib2 import AuthorizedHttp

    return AuthorizedHttp(
        get_credentials(config, workspace, interactive=interactive),
        http=httplib2.Http(timeout=HTTP_TIMEOUT_SECONDS))


def get_service(config: dict, workspace: str | None = None,
                interactive: bool = True):
    from googleapiclient.discovery import build

    return build(
        "drive", "v3",
        http=_authorized_http(config, workspace, interactive),
        cache_discovery=False,
    )


def get_docs_service(config: dict, workspace: str | None = None,
                     interactive: bool = True):
    from googleapiclient.discovery import build

    return build(
        "docs", "v1",
        http=_authorized_http(config, workspace, interactive),
        cache_discovery=False,
    )


# ------------------------------------------------------------ tabbed model

class DocBridge:
    """Binding between one local directory and one tabbed master Doc.

    The manuscript bridge (default everywhere) syncs the manuscript root
    with the manuscript master Doc: TOC-coupled tab order/hierarchy, rich
    manifest. The workspace bridge syncs `_profiles/` — observation-
    invisible declared context (market intelligence, positioning) — with
    a separate workspace Doc: free tab order, minimal manifest, same
    conflict/comment/adoption machinery."""

    def __init__(self, meta_key: str, root: Path, doc_name: str,
                 toc_sync: bool, rich_manifest: bool,
                 display_prefix: str = ""):
        self.meta_key = meta_key
        self.root = root
        self.doc_name = doc_name
        self.toc_sync = toc_sync
        self.rich_manifest = rich_manifest
        self.display_prefix = display_prefix


def manuscript_bridge(manuscript: dict) -> DocBridge:
    return DocBridge("gdocs", Path(manuscript["path"]),
                     manuscript["name"], toc_sync=True, rich_manifest=True)


def workspace_bridge(manuscript: dict) -> DocBridge:
    return DocBridge("gdocs_workspace",
                     Path(manuscript["path"]) / "_profiles",
                     f"{manuscript['name']} (workspace)",
                     toc_sync=False, rich_manifest=False,
                     display_prefix="_profiles/")


def _reading_order_files(bridge: DocBridge) -> list[str]:
    """Tab order for a bridge's files: TOC order for the manuscript root
    (reading_order falls back to alphabetical when no toc.toml exists —
    which is exactly right for the workspace directory).

    THE ONE INVERSION (§15.22, §2.5 row 19). Every other site excludes a
    sidecar; this one includes it, appended LAST, after the essays and
    before the manifest tab. The dictionary is edited in the Doc like an
    essay — that is the Sponsor's ruling — so it must have a tab, and a
    tab it does not have is a dictionary the author cannot reach from
    the place they actually work."""
    from .revisions import read_manuscript_files
    from .structure import (TOC_FILENAME, content_files, is_outside,
                            is_sidecar, reading_order, toc_outside)

    files = read_manuscript_files(bridge.root)
    order, _ = reading_order(files)
    # Files declared `outside` the book (toc.toml; papers, side pieces)
    # leave the reading order but are still mirrored: each gets a tab,
    # appended after the book and before the sidecars, so a new paper's
    # first push can land (nagarkar/authorllm#194).
    outside = toc_outside(files.get(TOC_FILENAME) or "")
    mirrored = sorted(n for n in content_files(files)
                      if is_outside(n, outside) and not is_sidecar(n))
    return (order + [n for n in mirrored if n not in order]
            + [n for n in sorted(files) if is_sidecar(n)])


def _doc_tabs(docs_service, master_id: str) -> list[tuple[str, str]]:
    """[(tab_id, title)] for every tab of the master Doc, document order."""
    doc = master_doc(docs_service, master_id)
    found: list[tuple[str, str]] = []

    def walk(tabs):
        for tab in tabs or []:
            props = tab.get("tabProperties", {})
            found.append((props.get("tabId"), props.get("title", "")))
            walk(tab.get("childTabs"))

    walk(doc.get("tabs"))
    return found


def _tab_end(docs_service, master_id: str, tab_id: str) -> int:
    """End index of a tab's body — the delete-before-rewrite bound."""
    doc = master_doc(docs_service, master_id)

    def find(tabs):
        for tab in tabs or []:
            if tab.get("tabProperties", {}).get("tabId") == tab_id:
                return tab
            hit = find(tab.get("childTabs"))
            if hit:
                return hit
        return None

    tab = find(doc.get("tabs")) or {}
    content = tab.get("documentTab", {}).get("body", {}).get("content", [])
    return content[-1]["endIndex"] if content else 1


def tab_url(master_id: str, tab_id: str | None = None) -> str:
    base = f"https://docs.google.com/document/d/{master_id}/edit"
    return f"{base}?tab={tab_id}" if tab_id else base


_DOC_ID_RE = re.compile(r"[A-Za-z0-9_-]+")


def parse_doc_id(text: str) -> str:
    """A Docs URL or a bare id -> the id. A URL carries it after /d/;
    anything else must be the id itself (letters, digits, - and _)."""
    text = (text or "").strip()
    m = re.search(r"/d/([A-Za-z0-9_-]+)", text)
    if m:
        return m.group(1)
    if _DOC_ID_RE.fullmatch(text):
        return text
    raise ValueError(f"not a Google Doc id or URL: {text!r}")


def bind_master(db: Database, manuscript: dict, doc_ref: str,
                docs_service, force: bool = False,
                bridge: DocBridge | None = None) -> dict:
    """Adopt an EXISTING master Doc for a manuscript that has none (a fresh
    workspace, a cloud session): record its id so 'doc pull' can fill the
    manuscript folder from its tabs instead of 'doc push' creating a new
    Doc. The Doc must be reachable and must carry a tab named exactly the
    manuscript's doc_name (the identity of an AuthorLM-managed Doc); the
    container tab is recorded too. A manuscript already bound to a
    different Doc keeps it unless `force`. Writes nothing to the Doc."""
    bridge = bridge or manuscript_bridge(manuscript)
    master_id = parse_doc_id(doc_ref)
    meta = _mapping(db, manuscript)
    entry = meta.setdefault(bridge.meta_key, {})
    current = entry.get("_master_id")
    if current and current != master_id and not force:
        raise LookupError(
            f"{manuscript['name']} is already bound to "
            f"{tab_url(current)}; pass --force to replace it")
    doc = _execute(docs_service.documents().get(
        documentId=master_id, includeTabsContent=False))
    tab_props: list[tuple[str, str]] = []
    walk_tabs(doc.get("tabs", []), tab_props, [])
    titles = [t for _, t in tab_props]
    container = next((tid for tid, t in tab_props if t == bridge.doc_name),
                     None)
    if container is None:
        raise LookupError(
            f"the Doc has no tab named '{bridge.doc_name}'; its tabs are: "
            + (", ".join(titles) or "none")
            + ". Bind the manuscript whose name matches, or rename the "
            "Doc's root tab.")
    if current != master_id:
        entry["_master_id"] = master_id
        entry["_doc_version"] = entry.get("_doc_version", 0) + 1
        if current:
            # Per-file tab ids belonged to the old Doc; a pull relinks them.
            for key in [k for k, v in entry.items()
                        if isinstance(v, dict) and "tab_id" in v]:
                del entry[key]
    entry["_container_tab"] = container
    _save_mapping(db, manuscript, meta)
    md_tabs = [t for t in titles if t.endswith(".md")]
    return {"doc_id": master_id, "url": tab_url(master_id),
            "container_tab": container, "tabs": md_tabs,
            "replaced": current if current and current != master_id else None}


def ensure_master(db: Database, manuscript: dict, meta: dict,
                  drive, docs_service, bridge: DocBridge | None = None) -> str:
    """One master Doc per bridge, one tab per file (tab title = the
    filename, reading order). Creates whatever is missing, retitles the
    tab of a renamed file, retires the blank default tab, drops old
    per-file doc links, and records _master_id plus per-file tab ids."""
    bridge = bridge or manuscript_bridge(manuscript)
    entry = meta.setdefault(bridge.meta_key, {})
    master_id = entry.get("_master_id")
    if not master_id:
        folder_id = _ensure_folder(manuscript, meta, drive)
        result = _execute(drive.files().create(
            body={"name": bridge.doc_name, "mimeType": GDOC_MIME,
                  "parents": [folder_id]},
            fields="id",
        ))
        master_id = entry["_master_id"] = result["id"]
        # Each new incarnation of the master Doc bumps the doc version.
        entry["_doc_version"] = entry.get("_doc_version", 0) + 1
    _retitle_tabs(docs_service, master_id, entry)
    # A linked file's tab is found by its tab id, whatever its title is
    # now: the author may have retitled it in the Doc, and finding it by
    # title alone added a second, blank tab and moved the link to it. The
    # next `doc pull` renames the file (`carry_tab_renames`). Titles find
    # only tabs no file is linked to.
    tabs = _doc_tabs(docs_service, master_id)
    live = {tid for tid, _ in tabs}
    linked = {name: e["tab_id"] for name, e in entry.items()
              if isinstance(e, dict) and e.get("tab_id") in live}
    taken = set(linked.values())
    existing = {title: tid for tid, title in tabs if tid not in taken}
    existing.update(linked)
    order = _reading_order_files(bridge)

    # The container tab: one protected root tab named exactly the
    # manuscript's DB name — the identifier of an AuthorLM-managed Doc.
    # Content tabs live nested under it, where the API can still move them
    # (root-level tabs reject all property updates — verified 2026-08-05).
    # Existing root tabs cannot be tucked in programmatically for the same
    # reason: that one-time migration is a human drag per tab.
    container_id = entry.get("_container_tab")
    try:
        if not container_id:
            container_id = existing.get(bridge.doc_name)
            if not container_id:
                reply = _execute(docs_service.documents().batchUpdate(
                    documentId=master_id,
                    body={"requests": [{"addDocumentTab": {
                        "tabProperties": {"title": bridge.doc_name}}}]},
                ))
                container_id = reply["replies"][0]["addDocumentTab"][
                    "tabProperties"]["tabId"]
            entry["_container_tab"] = container_id
        _write_container(docs_service, master_id, container_id)
    except Exception:
        container_id = entry.get("_container_tab")  # scaffolding, never fatal

    missing = [f for f in order if f not in existing]
    if missing:
        reply = _execute(docs_service.documents().batchUpdate(
            documentId=master_id,
            body={"requests": [
                {"addDocumentTab": {"tabProperties": {
                    "title": name,
                    **({"parentTabId": container_id}
                       if container_id else {})}}}
                for name in missing
            ]},
        ))
        for name, r in zip(missing, reply.get("replies", [])):
            existing[name] = r["addDocumentTab"]["tabProperties"]["tabId"]
    # The Reader load lives in the manifest tab now. A Doc from before
    # 2026-10-19 still has it as a `manifest.md` tab of its own: delete the
    # tab and its mapping entry, so it is neither pushed nor pulled again.
    old_load = existing.pop(OLD_READER_LOAD_TITLE, None)
    entry.pop(OLD_READER_LOAD_TITLE, None)
    if old_load:
        try:
            _execute(docs_service.documents().batchUpdate(
                documentId=master_id,
                body={"requests": [{"deleteTab": {"tabId": old_load}}]},
            ))
        except Exception:
            pass  # a stale derived tab is cosmetic, never fatal
    # The blank default tab is noise once real tabs exist.
    stray = [tid for title, tid in existing.items()
             if title not in order and title.startswith("Tab ")]
    if stray and len(existing) > len(stray):
        try:
            _execute(docs_service.documents().batchUpdate(
                documentId=master_id,
                body={"requests": [{"deleteTab": {"tabId": tid}}
                                   for tid in stray]},
            ))
        except Exception:
            pass  # a lingering empty default tab is cosmetic, never fatal
    for name in order:
        file_entry = entry.setdefault(name, {})
        file_entry.pop("doc_id", None)  # old per-file doc link, superseded
        file_entry["tab_id"] = existing[name]
    # The manifest tab identifies the manuscript and the Doc incarnation —
    # renaming the Doc in Drive is fine; the manifest stays authoritative.
    try:
        manifest_id = existing.get(MANIFEST_TITLE)
        if not manifest_id:
            reply = _execute(docs_service.documents().batchUpdate(
                documentId=master_id,
                body={"requests": [{"addDocumentTab": {
                    "tabProperties": {"title": MANIFEST_TITLE}}}]},
            ))
            manifest_id = reply["replies"][0]["addDocumentTab"][
                "tabProperties"]["tabId"]
        entry["_manifest_tab"] = manifest_id
        from .revisions import read_manuscript_files as _rmf
        from .structure import matter_map as _matter_map

        reader_load = None
        if bridge.rich_manifest:
            from . import manifest as mf

            try:
                reader_load = mf.compute(db, manuscript)
            except Exception:
                pass  # the report is derived — never fatal to the manifest
        _write_manifest(docs_service, master_id, manifest_id,
                        bridge.doc_name, entry.get("_doc_version", 1),
                        inventory=build_manifest_inventory(bridge.root),
                        stats=(build_manifest_stats(bridge.root)
                               if bridge.rich_manifest else None),
                        matter=_matter_map(_rmf(bridge.root)),
                        reader_load=reader_load)
    except Exception:
        pass  # the manifest is metadata — never fatal to a push

    # Tab order follows the TOC reading order, always: one move per call
    # with a fresh read between moves, until reality matches the TOC.
    desired_ids = [existing[name] for name in order]
    try:
        for _ in range(len(desired_ids) * 2):
            current_ids = [tid for tid, _ in _doc_tabs(docs_service, master_id)]
            move = next_tab_move(current_ids, desired_ids)
            if move is None:
                break
            _execute(docs_service.documents().batchUpdate(
                documentId=master_id, body={"requests": [move]}))
    except Exception:
        pass  # a stale order is cosmetic, never fatal to a push
    _save_mapping(db, manuscript, meta)
    return master_id


MANIFEST_TITLE = "manifest"
# The Reader load's own tab before it moved into the manifest tab.
OLD_READER_LOAD_TITLE = "manifest.md"


def build_manifest_inventory(root: Path) -> list[tuple[str, int, int]]:
    """(name, depth, word count) for every content file in TOC order,
    computed from the local files being pushed — the manifest records what
    the Doc SHOULD contain, so a Doc-side deletion is detectable from the
    Doc alone, without reference to local files."""
    from .revisions import read_manuscript_files
    from .structure import (TOC_FILENAME, content_files, parse_toc_tree,
                            reading_order)

    files = read_manuscript_files(root)
    prose = content_files(files)
    depth_by = dict(parse_toc_tree(files.get(TOC_FILENAME, "")))
    order, _ = reading_order(files)
    return [(n, depth_by.get(n, 0), len(prose[n].split()))
            for n in order if n in prose]


def manifest_text(manuscript_name: str, doc_version: int,
                  inventory: list[tuple[str, int, int]] | None = None,
                  stats: dict[str, dict] | None = None,
                  pushed_at: str | None = None,
                  matter: dict[str, str] | None = None,
                  reader_load: list[dict] | None = None) -> str:
    """The manifest tab's content: identifies the manuscript regardless of
    what the user renames the Doc to, records which incarnation of the
    master document this is, and inventories every chapter with its word
    count (hierarchy shown by indentation, magnitude by bar). Write-only:
    rewritten on every push, never read back — a Doc-side loss shows up as
    a tab missing from this list. The master manuscript bridge passes
    `reader_load` (manifest.compute's rows), which appends the Reader load
    report under the inventory."""
    from .db import now_iso

    lines = [f"Manuscript: {manuscript_name}",
             f"Doc version: {doc_version}",
             "Managed by AuthorLM — rewritten on every push. Write-only: "
             "never edited by hand, never read back as content."]
    if inventory:
        total = sum(w for _, _, w in inventory)
        lines += ["", f"Contents at last push — {len(inventory)} chapter(s), "
                      f"{total:,} words:", ""]
        peak = max((w for _, _, w in inventory), default=1) or 1
        for name, depth, words in inventory:
            bar = "█" * (round(words / peak * 20) or (1 if words else 0))
            line = f"{'    ' * depth}{name} — {words:,} words"
            s = (stats or {}).get(name)
            if s:
                line += (f" · ASL {s['asl']:.0f} · AWL {s['awl']:.1f}"
                         f" · FRE {s['fre']:.0f}")
            lines.append(f"{line}  {bar}")

        # Summary statistics (the numbers publishers ask about first).
        # Back matter = files the TOC marks matter="back".
        back = sum(words for name, _, words in inventory
                   if (matter or {}).get(name) == "back")
        substantive = sorted(w for _, _, w in inventory if w > 200)
        median = (substantive[len(substantive) // 2] if substantive else 0)
        summary = (f"Statistics: {total:,} words total"
                   + (f" ({total - back:,} main / {back:,} back matter)"
                      if back else "")
                   + f" · ~{total // 275} pages @275 w/pg"
                   + f" · ~{total / 240 / 60:.1f} h read")
        if substantive:
            summary += (f" · {len(substantive)} chapter(s) >200 words "
                        f"(median {median:,})")
        lines += ["", summary]
        if stats:
            lines.append("Codes: ASL avg sentence length (words) · AWL avg "
                         "word length (chars) · FRE Flesch Reading Ease, "
                         "approximate (higher = easier; 60–70 ≈ plain "
                         "English).")
        lines += ["", f"Pushed: {pushed_at or now_iso()[:16] + 'Z'}",
                  "If a chapter listed above has no matching tab, it was "
                  "deleted after this push."]
    if reader_load is not None:
        from .manifest import render_lines

        lines += render_lines(reader_load)
    return "\n".join(lines) + "\n"


def build_manifest_stats(root: Path) -> dict[str, dict]:
    """Per-chapter readability signals for the manifest, from local files."""
    from .manifest import chapter_stats
    from .revisions import read_manuscript_files
    from .structure import content_files

    files = content_files(read_manuscript_files(root))
    out = {}
    for name, text in files.items():
        s = chapter_stats(text)
        if s:
            out[name] = s
    return out


def _write_manifest(docs_service, master_id: str, tab_id: str,
                    manuscript_name: str, doc_version: int,
                    inventory: list[tuple[str, int, int]] | None = None,
                    stats: dict[str, dict] | None = None,
                    matter: dict[str, str] | None = None,
                    reader_load: list[dict] | None = None) -> None:
    requests: list[dict] = []
    end = _tab_end(docs_service, master_id, tab_id)
    if end > 2:
        requests.append({"deleteContentRange": {"range": {
            "tabId": tab_id, "startIndex": 1, "endIndex": end - 1}}})
    requests.append({"insertText": {
        "location": {"tabId": tab_id, "index": 1},
        "text": manifest_text(manuscript_name, doc_version, inventory,
                              stats, matter=matter,
                              reader_load=reader_load)}})
    _execute(docs_service.documents().batchUpdate(
        documentId=master_id, body={"requests": requests}))


CONTAINER_SENTINEL = ("Automatically generated by AuthorLM. "
                      "Do not delete.\n")


def _write_container(docs_service, master_id: str, tab_id: str) -> None:
    """The container tab's body is a fixed sentinel — rewritten on every
    push so hand edits never accumulate there. Content writes to root
    tabs work fine; only tabProperties updates are refused."""
    requests: list[dict] = []
    end = _tab_end(docs_service, master_id, tab_id)
    if end > 2:
        requests.append({"deleteContentRange": {"range": {
            "tabId": tab_id, "startIndex": 1, "endIndex": end - 1}}})
    requests.append({"insertText": {
        "location": {"tabId": tab_id, "index": 1},
        "text": CONTAINER_SENTINEL}})
    _execute(docs_service.documents().batchUpdate(
        documentId=master_id, body={"requests": requests}))


def next_tab_move(current: list[str], desired: list[str]) -> dict | None:
    """The single next reorder request bringing `current` toward `desired`
    (tab ids; ids absent from `desired` keep their place at the end), or
    None when the order already matches. One move per API call with a fresh
    read in between — immune to the API's batched-move index semantics.
    Pure — unit-testable without Google."""
    ordered = [tid for tid in desired if tid in current]
    keep = set(ordered)
    filtered = [tid for tid in current if tid in keep]
    for position, want in enumerate(ordered):
        if filtered[position] != want:
            occupant = filtered[position]
            return {"updateDocumentTabProperties": {
                "tabProperties": {"tabId": want,
                                  "index": current.index(occupant)},
                "fields": "index"}}
    return None


class TabAnchor(NamedTuple):
    """Where a tab starts in the whole-Doc export, read from the Docs API
    tab content. `level` is the opening heading's level (1-6), or 0 for a
    tab that opens with plain text (then `text` is that first paragraph)
    or holds no text at all (`text` empty). `before` is the plain text of
    the non-empty paragraphs that precede the heading in the tab: an
    epigraph, an `[Omit: all]` tag. `chapter` marks a `*.md` tab outside
    the illustrations subtree, the tabs that must open with a heading.
    `headings` is every heading in the tab, opener included, as (level,
    text), for the gate's check that a later tab's opener recurs in no
    earlier tab."""
    level: int
    text: str
    before: tuple[str, ...]
    chapter: bool
    headings: tuple[tuple[int, str], ...] = ()


def tab_anchors(tab_doc: dict | None) -> dict[str, TabAnchor]:
    """Each tab's `TabAnchor`, by title, from a
    `documents.get(includeTabsContent=True)` result: the first paragraph
    whose `paragraphStyle.namedStyleType` is `HEADING_n` gives the level
    and the text. The boundary for `split_tabbed_export`, whose export
    carries no tab-title headings."""
    out: dict[str, TabAnchor] = {}

    def walk(tabs: list, under_illus: bool) -> None:
        for t in tabs:
            title = t.get("tabProperties", {}).get("title", "")
            chapter = title.endswith(".md") and not under_illus
            body = t.get("documentTab", {}).get("body", {}).get("content", [])
            before: list[str] = []
            headings: list[tuple[int, str]] = []
            anchor: TabAnchor | None = None
            for el in body:
                para = el.get("paragraph", {})
                text = _plain("".join(r.get("textRun", {}).get("content", "")
                                      for r in para.get("elements", [])),
                              heading_marks=False)
                if not text:
                    continue
                named = para.get("paragraphStyle", {}).get(
                    "namedStyleType", "")
                if not named.startswith("HEADING_"):
                    if anchor is None:
                        before.append(text)
                    continue
                headings.append((int(named[-1]), text))
                if anchor is None:
                    anchor = TabAnchor(int(named[-1]), text, tuple(before),
                                       chapter)
            out[title] = (anchor or TabAnchor(
                0, before[0] if before else "", (), chapter)
            )._replace(headings=tuple(headings))
            walk(t.get("childTabs", []),
                 under_illus or title == ILLUS_TAB_TITLE)
    walk((tab_doc or {}).get("tabs", []), False)
    return out


def _plain(line: str, heading_marks: bool = True) -> str:
    """A markdown line as the words a reader sees: heading marks, emphasis,
    escapes and spacing gone, for matching against Docs API text.

    `heading_marks=False` is for the Docs API's own paragraph text, which
    carries no markdown heading marks: a leading `#` there is a word of the
    heading itself (a comic strip's title, `#1 · …`), which the export
    keeps, escaped (`# **\\#1 · …**`). Stripping it on the API side only
    made the strip's opening heading match no export line, and its tab
    read as missing from the Doc."""
    t = re.sub(r"^\s*#+\s*", "", line) if heading_marks else line
    t = t.replace("\\", "")
    t = re.sub(r"[*_`]", "", t)
    return " ".join(t.split())


_HEADING_LINE = re.compile(r"^\s{0,3}(#{1,6})\s")


def _heading_level(line: str) -> int:
    """The level of a markdown heading line (`# **Text**`), 0 otherwise."""
    m = _HEADING_LINE.match(line)
    return len(m.group(1)) if m else 0


def check_tab_anchors(order: list[str], anchors: dict[str, TabAnchor]) -> None:
    """The gate every split of the whole-Doc export runs first (pull,
    reconcile, the marked-text fetches): every opening heading is unique
    across tabs on (level, text) and recurs as no heading, opening or
    inner, of an earlier tab in `order` (the forward search would stop at
    that earlier heading); and every chapter tab that holds text opens
    with a heading. Stops with a `LookupError` that names the tabs and
    the heading, or the tab and its first line. A later echo, in a later
    tab or as prose anywhere, is allowed."""
    seen: dict[tuple[int, str], tuple[str, bool]] = {}
    for title in order:
        a = anchors.get(title)
        if a is None:
            continue
        if a.level:
            key = (a.level, a.text)
            if key in seen:
                earlier, opener = seen[key]
                where = ("both open with the heading" if opener else
                         f"share the heading")
                raise LookupError(
                    f"tabs '{earlier}' and '{title}' {where} "
                    f"{'#' * a.level} {a.text}"
                    + ("" if opener else f" ('{title}' opens with it; "
                       f"'{earlier}' holds it as a heading inside)")
                    + "; retitle one so every tab's opening heading is "
                    "unique and recurs in no earlier tab")
            for k, h in enumerate(a.headings):
                seen.setdefault(h, (title, k == 0))
        elif a.chapter and a.text:
            raise LookupError(
                f"tab '{title}' opens with plain text, not a heading "
                f"(every tab must open with a heading); its first line "
                f"is: {a.text!r}")


def _back_over(lines: list[str], plain: list[str], at: int,
               before: tuple[str, ...], floor: int) -> int:
    """The line the tab's section starts on: `at` (the matched heading
    line) backed up over the export paragraphs (blank-line-separated
    units) that hold the tab's `before` paragraphs, last first. A unit
    counts only when its plain text equals one `before` paragraph, or
    equals several consecutive `before` paragraphs the export joined
    into one unit; a longer prior-tab line that merely contains the
    epigraph as a substring stops the back-up short rather than
    stealing that line."""
    start = at
    idx = len(before) - 1
    while idx >= 0:
        j = start - 1
        while j >= floor and not lines[j].strip():
            j -= 1
        if j < floor:
            break
        k = j
        while k - 1 >= floor and lines[k - 1].strip():
            k -= 1
        unit = " ".join(plain[k:j + 1])
        # Exact partition of the unit into a trailing run of still-pending
        # before paragraphs (one alone, or several soft-break-joined).
        matched_from = None
        parts: list[str] = []
        for i in range(idx, -1, -1):
            parts.insert(0, before[i])
            joined = " ".join(parts)
            if joined == unit:
                matched_from = i
                break
            if len(joined) > len(unit):
                break
        if matched_from is None:
            break
        start = k
        idx = matched_from - 1
    return start


def _split_by_anchors(text: str, order: list[str],
                      anchors: dict[str, TabAnchor]) -> dict[str, str]:
    """Split the export at each tab's anchor, in tab order, searching
    forward only: a heading line of the anchor's level whose plain text
    equals the anchor's (a non-heading line never matches a heading
    anchor), backed up over the tab's `before` paragraphs. A tab that
    opens with plain text (AuthorLM's own container, manifest,
    illustrations and prompt tabs; a hand-made scratch tab) starts at the
    non-heading line equal to its first paragraph. A tab with no text
    gets an empty section; a tab whose anchor is not found gets none
    (reported missing, never guessed)."""
    check_tab_anchors(order, anchors)
    lines = text.splitlines()
    plain = [_plain(l) for l in lines]
    level = [_heading_level(l) for l in lines]
    starts: list[tuple[int, str]] = []
    empty: list[str] = []
    pos = 0
    for title in order:
        a = anchors.get(title)
        if a is None or not a.text:
            empty.append(title)
            continue
        for i in range(pos, len(lines)):
            if level[i] == a.level and plain[i] == a.text:
                starts.append((_back_over(lines, plain, i, a.before, pos),
                               title))
                pos = i + 1
                break
    out = {t: "\n" for t in empty}
    for k, (i, title) in enumerate(starts):
        end = starts[k + 1][0] if k + 1 < len(starts) else len(lines)
        out[title] = "\n".join(lines[i:end]).strip() + "\n"
    return out


def split_tabbed_export(text: str, known_files,
                        order: list[str] | None = None,
                        anchors: dict[str, TabAnchor] | None = None
                        ) -> dict[str, str]:
    """Split a whole-master markdown export into per-file sections. An
    export that carries tab titles as top-level headings ('# **<title>**')
    splits on them: only headings naming a known mapped file are
    boundaries — content headings, even H1s, pass through untouched. An
    export without them (Google's, since 2026-10) splits by `anchors`,
    each tab's opening heading (`tab_anchors`, `_split_by_anchors`).

    `order` is the tab titles in true document order (the Docs API's tab
    tree, e.g. from `walk_tabs`). When given, a name in `order` only
    starts a new section at its correct position in that sequence — so a
    prose heading that happens to repeat some *other* tab's title, out of
    turn, is never mistaken for a boundary (it-x7-2). A known name absent
    from `order` (no positional info for it, e.g. docs_service wasn't
    available) still matches anywhere, as before."""
    pattern = re.compile(r"^#\s+\*{0,2}(.+?)\*{0,2}\s*$")
    sections: dict[str, list[str]] = {}
    current: str | None = None
    positioned = list(order) if order else []
    idx = 0
    for line in text.splitlines():
        match = pattern.match(line)
        # The export escapes underscores in a tab title
        # ("phil/claims\\_premises1.md"); unescape so the title
        # matches the tab tree, else every later tab reads as missing.
        name = (match.group(1).strip().replace("\\_", "_")
                if match else None)
        boundary = False
        if name is not None:
            if idx < len(positioned) and name == positioned[idx]:
                boundary = True
                idx += 1
            elif name in known_files and name not in positioned:
                boundary = True
        if boundary:
            current = name
            sections[current] = []
            continue
        if current is not None:
            sections[current].append(line)
    found = {name: "\n".join(lines).strip() + "\n"
             for name, lines in sections.items()}
    # No tab-title headings for the tabs the Docs API lists: the export
    # carries none. Find each tab by its opening heading instead. One
    # match is not enough to trust: a title page whose H1 is the book's
    # name equals the container tab's title by coincidence
    # (it-448105775835), so an export with real tab titles must match at
    # least two of them.
    if order and anchors and (
            sum(t in found for t in order) < min(2, len(order))):
        return _split_by_anchors(text, list(order), anchors)
    return found


# ---------------------------------------------------------------- mapping

class _Loaded(dict):
    """The metadata as `_mapping` read it, with a copy of what was read
    (`seen`), so `_save_mapping` can write back only what this caller
    changed."""
    seen: dict


def _read_metadata(db: Database, manuscript: dict) -> dict:
    return loads(
        db.one("SELECT metadata FROM manuscripts WHERE id = ?",
               (manuscript["id"],))["metadata"], {}
    )


def _mapping(db: Database, manuscript: dict) -> dict:
    meta = _Loaded(_read_metadata(db, manuscript))
    meta.seen = copy.deepcopy(dict(meta))
    return meta


def _merge_changes(seen: dict, mine: dict, now: dict) -> dict:
    """`now` with every key `mine` changed since `seen` applied, key by
    key down through nested dicts; keys this caller never touched keep
    their current value."""
    out = dict(now)
    for key in set(seen) | set(mine):
        if key not in mine:
            out.pop(key, None)
        elif key not in seen or seen[key] != mine[key]:
            old, new, cur = seen.get(key), mine[key], now.get(key)
            if isinstance(old, dict) and isinstance(new, dict) and isinstance(cur, dict):
                out[key] = _merge_changes(old, new, cur)
            else:
                out[key] = new
    return out


def _save_mapping(db: Database, manuscript: dict, meta: dict) -> None:
    """Write the caller's changes onto the CURRENT metadata, never its
    whole stale copy (2026-10-26: a push of bind-again.md loaded the
    metadata, rewrote its tab for several seconds, then saved, and the
    read-again.md push that landed meanwhile lost its pushed_hash; the
    next push was then declined as "doc has changed"). A dict that did
    not come from `_mapping` is written whole, as before."""
    if isinstance(meta, _Loaded):
        merged = _merge_changes(meta.seen, dict(meta),
                                _read_metadata(db, manuscript))
        meta.seen = copy.deepcopy(dict(meta))
    else:
        merged = meta
    db.update("manuscripts", manuscript["id"], {"metadata": json.dumps(merged)})


def mapped_files(links: dict, root: Path | None = None) -> list[str]:
    """The essay files that have a tab: every link with a tab_id, less
    any whose file was retired (gone from the manuscript, present in
    _retired/). A retired file's tab is no longer the bridge's business,
    so a link an older `doc retire` left behind never yields a "no tab
    found" warning or a split boundary of its own."""
    from .docs import RETIRED_DIR

    def retired(f: str) -> bool:
        return (root is not None and not (root / f).exists()
                and (root / RETIRED_DIR / Path(f).name).exists())

    return [f for f, e in links.items()
            if not f.startswith("_") and isinstance(e, dict)
            and e.get("tab_id") and not retired(f)]


def drop_link(db: Database, manuscript: dict, relpath: str,
              meta_key: str = "gdocs") -> bool:
    """Forget `relpath`'s Doc link (`doc retire` calls this). The tab
    itself is left in the Doc for the author to delete. True when a
    link was dropped."""
    meta = _mapping(db, manuscript)
    links = meta.get(meta_key, {})
    if relpath not in links:
        return False
    del links[relpath]
    _save_mapping(db, manuscript, meta)
    return True


def rename_link(db: Database, manuscript: dict, old: str, new: str,
                meta_key: str = "gdocs") -> bool:
    """Carry `old`'s Doc link to `new` (`docs.carry_rename` calls this):
    the same tab id, push base and checkout, under the new name. Google
    is not called. The tab still carries its old title, so the entry
    records it as `tab_title`, and the next push or pull that holds a
    Docs service retitles the tab (`_retitle_tabs`) instead of adding a
    second one. The recorded tab tree (`_tab_structure`) is renamed with
    it. True when a link was carried."""
    meta = _mapping(db, manuscript)
    links = meta.get(meta_key, {})
    entry = links.get(old)
    if not isinstance(entry, dict) or new in links:
        return False
    del links[old]
    if entry.get("tab_id"):
        # Renamed twice between pushes: the Doc still shows the first title.
        entry.setdefault("tab_title", old)
        if entry["tab_title"] == new:
            del entry["tab_title"]
    links[new] = entry
    if links.get("_tab_structure"):
        links["_tab_structure"] = [
            [new if name == old else name for name in pair]
            for pair in links["_tab_structure"]]
    _save_mapping(db, manuscript, meta)
    return True


def _retitle_tabs(docs_service, master_id: str, entry: dict) -> list[str]:
    """Give each tab whose file was renamed (`rename_link` left its old
    title in `tab_title`) the file's new name, so tabs keep matching
    files by title. Returns the files retitled. A tab the Doc no longer
    has needs no title: its mark is dropped and the caller adds a tab as
    for any new file. A title Google declines to change stops the push
    with the hand repair, never a second tab."""
    pending = {name: e for name, e in entry.items()
               if isinstance(e, dict) and e.get("tab_title")
               and e.get("tab_id")}
    if not pending:
        return []
    title_of = dict(_doc_tabs(docs_service, master_id))
    retitled = []
    for name, file_entry in pending.items():
        current = title_of.get(file_entry["tab_id"])
        if current is not None and current != name:
            try:
                _execute(docs_service.documents().batchUpdate(
                    documentId=master_id,
                    body={"requests": [{"updateDocumentTabProperties": {
                        "tabProperties": {"tabId": file_entry["tab_id"],
                                          "title": name},
                        "fields": "title"}}]},
                ))
            except Exception as err:
                raise LookupError(
                    f"could not retitle the Doc tab '{current}' to "
                    f"'{name}' ({err}). Rename the tab to '{name}' by hand "
                    "in the Doc, then push again.") from err
            retitled.append(name)
        del file_entry["tab_title"]
    return retitled


def carry_tab_renames(db: Database, manuscript: dict, docs_service) -> dict:
    """Rename each chapter whose tab the author retitled in the master
    Doc: the file takes the tab's title and its records follow
    (`docs.carry_rename`). `doc pull` calls this before it reads the text,
    so the tab is then found under its new name. A title without `.md` is
    read as the file name without its extension; the pull that follows
    puts the `.md` back on the tab.

    A checked-out file is renamed like any other: the Doc is where it was
    renamed. Everything else `docs.check_rename` will not rename past is
    left as it is, file and tab, and reported. A file that was itself
    renamed since the last push keeps that name, and its tab takes it
    (`_retitle_tabs`). Does nothing while the manuscript's `document_ids`
    setting is off, or for tabs of the illustrations subtree.

    Returns `{renamed: [carry report], declined: [{file, title, reason}]}`.
    The caller collects before (so the text as it stood is in a snapshot)
    and after (so the rename is observed)."""
    from collections import Counter

    from . import docs
    from .revisions import ordered_renames

    report: dict = {"renamed": [], "declined": []}
    links = _mapping(db, manuscript).get("gdocs", {})
    master_id = links.get("_master_id")
    if (not master_id or docs_service is None
            or not docs.document_ids_enabled(db, manuscript)):
        return report
    try:
        tabs = master_doc(docs_service, master_id).get("tabs", [])
    except Exception:  # noqa: BLE001 — the pull that follows reports it
        return report
    tab_props: list[tuple[str, str]] = []
    walk_tabs(tabs, tab_props, [])
    title_of = dict(tab_props)
    times_used = Counter(title for _, title in tab_props)
    at_root = {t.get("tabProperties", {}).get("tabId") for t in tabs}
    reserved = {MANIFEST_TITLE, OLD_READER_LOAD_TITLE, ILLUS_TAB_TITLE,
                manuscript["name"]}

    def declined(name: str, title: str, reason: str) -> None:
        report["declined"].append(
            {"file": name, "title": title, "reason": reason})

    wanted: dict[str, str] = {}
    for name in mapped_files(links, Path(manuscript["path"])):
        entry = links[name]
        title = title_of.get(entry["tab_id"])
        if title is None or title == name or entry.get("tab_title"):
            continue
        new = title.strip()
        if times_used[title] > 1:
            declined(name, title, "another tab has the same title")
        elif not new or new in reserved:
            declined(name, title, "AuthorLM uses that title itself")
        elif new.endswith(".md"):
            wanted[name] = new
        elif ".md" in new or "/" in new:
            declined(name, title, "the title is not a file name ending in "
                                  "'.md'")
        elif entry["tab_id"] in at_root:
            declined(name, title, "a tab outside the manuscript's own tab "
                     f"needs the whole file name: title it '{new}.md'")
        else:
            wanted[name] = new + ".md"
    for name, new in ordered_renames(wanted):
        try:
            old, new = docs.check_rename(db, manuscript, name, new,
                                         from_doc=True)
            report["renamed"].append(docs.carry_rename(
                db, manuscript, old, new, move_file=True))
        except (LookupError, ValueError, OSError) as err:
            declined(name, title_of[links[name]["tab_id"]], str(err))
    return report


def doc_status(db: Database, manuscript: dict) -> dict:
    """relpath → {doc_id, checked_out, …} for every linked file."""
    return _mapping(db, manuscript).get("gdocs", {})


def _resolve(bridge: DocBridge, query: str) -> tuple[str, Path]:
    from .docs import _match

    candidates = iter_manuscript_paths(bridge.root)
    path = _match(candidates, query)
    relpath = str(path.relative_to(bridge.root))
    return relpath, path


# --------------------------------------------------------------- push/pull

FOLDER_MIME = "application/vnd.google-apps.folder"


def _ensure_folder(manuscript: dict, meta: dict, service) -> str:
    """One Drive folder per manuscript ('AuthorLM — <name>'), created on
    first push and remembered by id. Moving or renaming it later is fine —
    everything is id-based."""
    entry = meta.setdefault("gdocs", {})
    if entry.get("_folder_id"):
        return entry["_folder_id"]
    result = _execute(service.files().create(
        body={"name": f"AuthorLM — {manuscript['name']}", "mimeType": FOLDER_MIME},
        fields="id",
    ))
    entry["_folder_id"] = result["id"]
    return result["id"]


def comment_bearing(db: Database, manuscript: dict, bridge: DocBridge,
                    relpath: str, service,
                    margin: "Margin | None" = None) -> bool:
    """True when the live Doc holds an open comment that anchors to this
    file's tab — or one whose anchor cannot be attributed to any file
    (it could be anywhere, including here). A rebuild push would orphan
    those anchors (it-77ef98f5289e); the caller routes such tabs through
    the surgical diff push. Fetch failure counts as bearing: when the
    margin's state is unknown, the safe path is the one that cannot
    destroy it."""
    links = _mapping(db, manuscript).get(bridge.meta_key, {})
    entry = links.get(relpath)
    if not links.get("_master_id") or not (
            isinstance(entry, dict) and entry.get("tab_id")):
        return False  # no tab yet — nothing anchored to protect
    try:
        comments = _open_comments(service, links["_master_id"], margin)
    except Exception:
        return True
    if not comments:
        return False
    from .revisions import read_manuscript_files

    files = {bridge.display_prefix + rel: text
             for rel, text in read_manuscript_files(bridge.root).items()}
    mine = bridge.display_prefix + relpath
    for c in comments:
        quote = (c.get("quotedFileContent") or {}).get("value", "")
        rel, _ = locate_quote(files, quote)
        if rel is None or rel == mine:
            return True
    return False


def _tab_is_empty(db: Database, manuscript: dict, bridge: DocBridge,
                  relpath: str, docs_service) -> bool:
    """True when the file's tab exists but holds no paragraphs. A failed
    read counts as not empty: when the tab's state is unknown, the safe
    path is the surgical one."""
    links = _mapping(db, manuscript).get(bridge.meta_key, {})
    entry = links.get(relpath)
    master_id = links.get("_master_id")
    if docs_service is None or not master_id or not (
            isinstance(entry, dict) and entry.get("tab_id")):
        return False
    try:
        return not _doc_paragraphs(docs_service, master_id, entry["tab_id"])
    except Exception:
        return False


def _rewrite_tab(service, docs_service, master_id: str, tab_id: str,
                 markdown: str, temp_name: str) -> None:
    """Rebuild one tab's body from markdown: temp-doc import (Google owns
    the conversion) → transplant into the tab → temp deleted."""
    from googleapiclient.http import MediaInMemoryUpload

    media = MediaInMemoryUpload(markdown.encode("utf-8"),
                                mimetype=MARKDOWN_MIME)
    temp = _execute(service.files().create(
        body={"name": temp_name, "mimeType": GDOC_MIME},
        media_body=media, fields="id",
    ))
    try:
        temp_doc = _execute(docs_service.documents().get(documentId=temp["id"]))
    finally:
        _execute(service.files().delete(fileId=temp["id"]))

    requests: list[dict] = []
    end = _tab_end(docs_service, master_id, tab_id)
    if end > 2:
        requests.append({"deleteContentRange": {"range": {
            "tabId": tab_id, "startIndex": 1, "endIndex": end - 1}}})
    requests += transplant_requests(temp_doc, tab_id)
    if requests:
        _execute(docs_service.documents().batchUpdate(
            documentId=master_id, body={"requests": requests}))


# The remedy each producer's pending forms are settled by. A refusal
# that names the wrong verb is worse than a refusal that names none.
_SETTLE_REMEDY = {"critique": "critique resolve {file}",
                  "filter": "filter resolve {file}",
                  "footnote": "footnote resolve {file}",
                  "explain": "explain resolve {file}",
                  "suggestion": "suggestion resolve {file}",
                  "clip": "clip resolve {file}"}


def forms_pending(db: Database, manuscript_id: str,
                  relpath: str) -> str | None:
    """The `origin_type` of any pending form on this file, or None.

    Generalized from `critique_forms_pending` over `origin_type`
    (filter-pass design §2.3 / §6 step 4b). It filtered on
    `origin_type = 'critique'` only, so a file carrying a FILTER's
    written forms sailed past it and pushed its markers straight into
    the Doc — where the next pull would overwrite the local file and
    silently discard the resolve. Returning the origin rather than a bool
    is what lets the refusal name the right remedy."""
    row = db.one(
        "SELECT origin_type FROM doc_threads WHERE manuscript_id = ? "
        "AND file = ? AND state = 'written' "
        "ORDER BY created_at, id LIMIT 1",
        (manuscript_id, relpath),
    )
    return row["origin_type"] if row else None


# A form and its record are one thing in two halves (owner): every form in a
# tab has exactly one open record, and every open record has its form in
# the tab. Whatever writes or takes out a form changes both together, and
# `form_pairs_check` (on `authorlm doctor -m`) reports any half left alone
# (nagarkar/authorllm#639).
FORM_RECORD_STATES = ("written", "proposed", "conversation")


def _open_form_records(db: Database, manuscript: dict,
                       relpath: str) -> list[dict]:
    """`relpath`'s open form records (`FORM_RECORD_STATES`), oldest
    first, each with its metadata decoded under `meta`."""
    rows = db.all(
        "SELECT id, origin_type, state, proposed_old, proposed_new, "
        "metadata, created_at FROM doc_threads WHERE manuscript_id = ? "
        "AND file = ? "
        f"AND state IN ({','.join('?' * len(FORM_RECORD_STATES))}) "
        "ORDER BY created_at, id",
        (manuscript["id"], relpath, *FORM_RECORD_STATES))
    out = []
    for r in rows:
        r = dict(r)
        r["meta"] = loads(r.get("metadata"), {}) or {}
        out.append(r)
    return out


def record_origin(record: dict) -> str:
    """Who staged a form record: an outside caller's name, else the
    producer (`origin_type`)."""
    meta = record.get("meta")
    if meta is None:
        meta = loads(record.get("metadata"), {}) or {}
    return meta.get("origin") or record.get("origin_type") or "?"


_OWN_LINE_INSERT = re.compile(r"^\s*\{\{.*\}\}\s*$")


def insertion_form_anchor(marked: str, start: int) -> str:
    """The paragraph an own-line insertion form at `marked[start:]`
    follows, as the tab reads with every form taken as its OLD half:
    other insertion forms stacked above it are skipped, so each of them
    names the same paragraph. "" at the head of the tab."""
    before = form_grammar.strip_pending(marked[:start])[0]
    for chunk in reversed(re.split(r"\n\s*\n", before)):
        lines = [ln for ln in chunk.split("\n")
                 if ln.strip() and not _OWN_LINE_INSERT.match(ln)]
        if lines:
            return "\n".join(lines).strip()
    return ""


def pair_forms(records: list[dict], marked: str) -> dict[str, dict]:
    """record id → its form in `marked` (a tab's text with its forms
    intact), for open form records of one file, whoever staged them.

    A replacement pairs on its old half (exactly, then as the Doc
    renders it), first unclaimed form first. An addition pairs on the
    paragraph it follows: its `anchor_text` against the paragraph above
    the form (`insertion_form_anchor`). Exact new text is matched before
    any rewording, across every record: first at the same anchor, then
    anywhere (an anchor that moved); only then does a reworded form
    pair, with the record at its anchor whose text reads closest. A
    record staged before anchors were kept pairs by count, first with
    first, last of all."""
    from . import lint

    def meta_of(r: dict) -> dict:
        if "meta" in r:
            return r["meta"] or {}
        return loads(r.get("metadata"), {}) or {}

    forms = form_grammar.pending_forms(marked or "")
    pairs: dict[str, dict] = {}
    taken: set[int] = set()
    replaces = [r for r in records if r.get("proposed_old")]
    for same in (lambda a, b: a == b,
                 lambda a, b: rendered_text(a) == rendered_text(b)):
        for r in replaces:
            if r["id"] in pairs:
                continue
            hit = next((f for f in forms if f["kind"] == "replace"
                        and f["start"] not in taken
                        and same(f["old"], r["proposed_old"])), None)
            if hit is not None:
                taken.add(hit["start"])
                pairs[r["id"]] = hit

    inserts = [r for r in records if not r.get("proposed_old")]
    anchored = [r for r in inserts if "anchor_text" in meta_of(r)]
    legacy = [r for r in inserts if "anchor_text" not in meta_of(r)]
    free = [f for f in forms if f["kind"] == "insert"]
    above = {f["start"]: insertion_form_anchor(marked, f["start"])
             for f in free}

    def claim(f: dict, r: dict) -> None:
        pairs[r["id"]] = f
        free.remove(f)

    def open_at(f: dict, same_anchor: bool) -> list[dict]:
        return [r for r in anchored if r["id"] not in pairs and (
            not same_anchor
            or meta_of(r)["anchor_text"] == above[f["start"]])]

    for same_anchor in (True, False):       # exact text first
        for f in list(free):
            hit = next((r for r in open_at(f, same_anchor)
                        if r["proposed_new"] == f["new"]), None)
            if hit is not None:
                claim(f, hit)
    for f in list(free):                    # then the closest rewording
        group = open_at(f, True)
        if not group:
            continue
        k, _ = lint.closest_by_ratio(
            f["new"], [r["proposed_new"] or "" for r in group],
            lambda t: " ".join(t.split()))
        claim(f, group[k if k is not None else 0])
    for f in list(free):                    # legacy records: by count
        hit = next((r for r in legacy if r["id"] not in pairs), None)
        if hit is not None:
            claim(f, hit)
    return pairs


def foreign_form_starts(marked: str, own: list[dict],
                        foreign: list[dict]) -> set[int]:
    """Where in `marked` the forms of `foreign` records sit, when every
    record of the file is paired at once (`pair_forms`): the forms one
    producer's resolve or ruling must leave alone."""
    if not foreign:
        return set()
    ids = {r["id"] for r in foreign}
    return {f["start"] for rid, f in pair_forms(
        list(own) + list(foreign), marked).items() if rid in ids}


def unpaired_forms(db: Database, manuscript: dict, relpath: str,
                   marked: str) -> dict:
    """The halves of `relpath`'s forms that lost their partner, read from
    the tab's marked markdown `marked`: {"forms": [form...] in the tab
    with no open record, "records": [row...] open with no form in the
    tab}. Pairing is `pair_forms`: a replacement on its old half, an
    addition on the paragraph it follows and its text."""
    rest = _open_form_records(db, manuscript, relpath)
    pairs = pair_forms(rest, marked or "")
    used = {f["start"] for f in pairs.values()}
    lone_forms = [f for f in form_grammar.pending_forms(marked or "")
                  if f["start"] not in used]
    records = [r for r in rest if r["id"] not in pairs]
    for r in records:
        r.pop("meta", None)
    return {"forms": lone_forms, "records": records}


def in_place_view(db: Database, manuscript: dict, relpath: str,
                  local_text: str, service, docs_service) -> dict:
    """How new forms go into a tab that already carries open forms,
    without the levelling push that would wipe them (`api.stage_revisions`).

    The tab is read back (`tab_marked_markdown`) and lined up with the
    file paragraph by paragraph, every open form read as its OLD half.
    Returns {"paragraphs": the tab's paragraphs with their forms,
    "to_tab": {file paragraph → tab paragraph} (1-based) for each file
    paragraph the tab holds word for word, "forms_at": {tab paragraph →
    [forms in it]}, "marked"}. A file paragraph missing from `to_tab`
    was edited locally since the tab was written (`local_ahead`): no
    form can go there until a push, which waits for the open forms.

    Raises LookupError, naming the fix, when no form can go in at all:
    the tab is gone, a form in it lost a marker, or the author edited
    the tab outside its forms (`changed`, `conflict`). That edit has to
    come home first, and a pull is not the way while forms are out: the
    resolve of the open forms brings it home."""
    import difflib

    from .revisions import _paragraphs

    fetched = tab_marked_markdown(db, manuscript, relpath, service,
                                  docs_service)
    state = fetched["state"]
    if state == "missing":
        raise LookupError(f"{relpath} has no tab in the master Doc export "
                          "— its tab is gone")
    if fetched.get("marker_warnings"):
        raise LookupError(f"{relpath}'s tab has a form that lost a marker "
                          "(<<, >>, {{ or }}); mend or remove it in the Doc "
                          "first")
    if state in ("changed", "conflict"):
        raise LookupError(
            f"{relpath}'s tab was edited outside its open forms since they "
            f"were written, so new forms cannot go in beside them without "
            f"losing that edit. Resolve the tab's open forms first (their "
            f"resolve brings the edit home), then stage again")
    marked = fetched["marked"] or ""
    tab = _paragraphs(marked)
    plain = [(k, form_grammar.strip_pending(p)[0].strip())
             for k, p in enumerate(tab, 1)]
    plain = [(k, p) for k, p in plain if p]
    local = _paragraphs(local_text)
    cores = [paragraph_core(p) for p in local]
    to_tab: dict[int, int] = {}
    ambiguous: set[int] = set()
    words = [p for _, p in plain]
    if [c for c in cores if c] == words:
        # Level (`unchanged`): the file's paragraphs ARE the tab's, in
        # order, so each maps to its own place and no copy is a guess.
        ks = iter(k for k, _ in plain)
        to_tab = {i: next(ks) for i, c in enumerate(cores, 1) if c}
    else:
        # The file moved since the tab was written (`local_ahead`): line
        # the two up, and leave unmapped any paragraph whose words occur
        # more than once, since which copy in the tab it is cannot be
        # told from an alignment.
        from collections import Counter

        seen = Counter(c for c in cores if c) + Counter(words)
        matcher = difflib.SequenceMatcher(None, cores, words,
                                          autojunk=False)
        for block in matcher.get_matching_blocks():
            for j in range(block.size):
                core = cores[block.a + j]
                if not core:
                    continue
                if seen[core] > 2:
                    ambiguous.add(block.a + j + 1)
                    continue
                to_tab[block.a + j + 1] = plain[block.b + j][0]
        ambiguous.update(i for i, c in enumerate(cores, 1)
                         if c and seen[c] > 2 and i not in to_tab)
    forms_at = {}
    for k, p in enumerate(tab, 1):
        found = form_grammar.pending_forms(p)
        if found:
            forms_at[k] = found
    return {"paragraphs": tab, "to_tab": to_tab, "forms_at": forms_at,
            "ambiguous": ambiguous, "marked": marked, "state": state}


def form_collision(view: dict, kind: str, local_n: int,
                   old: str = "") -> str | None:
    """Why a new form cannot be marked in a tab that has open forms
    (`in_place_view`), or None when it can. A replacement collides when
    its old text overlaps an open form there; an insertion when the
    paragraph it follows holds an open form, since it cannot then be
    found plainly in the tab. Either is also held when its paragraph
    was edited locally and the tab still has the old wording, or when
    its words repeat in a file edited since the tab was written (which
    copy is meant cannot be told). A replacement is held too when
    another open form anywhere in the tab replaces the very same words:
    two such forms could not be told apart when they are paired back to
    their records. Only the occurrence the writer marks (the first in
    its paragraph) is checked for overlap."""
    if local_n == 0:
        return None

    def named(f: dict) -> str:
        return "«" + (f["old"] or f["new"])[:60] + "»"

    if kind == "replace":
        for forms_here in view["forms_at"].values():
            twin = next((f for f in forms_here if f["kind"] == "replace"
                         and rendered_text(f["old"]) == rendered_text(old)),
                        None)
            if twin is not None:
                return (f"another open form in the tab replaces the same "
                        f"words ({named(twin)}); two open forms on the same "
                        f"words cannot be told apart, so stage it again "
                        f"once that form is resolved")
    m = view["to_tab"].get(local_n)
    if m is None and local_n in view.get("ambiguous", ()):
        return ("its paragraph's words occur more than once and the file "
                "was edited since the tab was written, so which copy in "
                "the tab is meant cannot be told; it can go in after the "
                "tab's open forms are resolved and the file is pushed")
    if m is None:
        return ("its paragraph was edited in the file since the tab was "
                "written, and the tab still shows the old wording; it can "
                "go in after the tab's open forms are resolved and the "
                "file is pushed")
    forms = view["forms_at"].get(m) or []
    if not forms:
        return None
    para = view["paragraphs"][m - 1]
    if kind == "insert":
        return (f"the paragraph it follows holds an open form in the tab "
                f"({named(forms[0])}), so it cannot be found plainly there; "
                f"stage it again once that form is resolved")
    # The writer marks the FIRST occurrence in the paragraph (see
    # `_occurrence`): that one must be clear of every form; a later copy
    # inside a form does not matter.
    at = para.find(old)
    hit = forms[0] if at < 0 else next(
        (f for f in forms if at < f["end"] and f["start"] < at + len(old)),
        None)
    if hit is not None:
        return (f"overlaps an open form in the tab ({named(hit)}); "
                f"stage it again once that form is resolved")
    return None


_SENTENCE_END = re.compile(r"(?<=[.!?…])\s+")
_WORD = re.compile(r"\w+")


def likeness(a: str, b: str) -> float:
    """How alike two passages read, 0..1: the mean of difflib's
    character ratio and the share of words they have in common, so a
    sentence whose words were reordered still reads close to its old
    self, and one that only shares letters does not."""
    import difflib
    from collections import Counter

    chars = difflib.SequenceMatcher(None, a, b, autojunk=False).ratio()
    wa = Counter(w.lower() for w in _WORD.findall(a))
    wb = Counter(w.lower() for w in _WORD.findall(b))
    total = sum(wa.values()) + sum(wb.values())
    words = 2 * sum((wa & wb).values()) / total if total else 0.0
    return (chars + words) / 2


def _closest_span(needle: str, paragraph: str) -> tuple[float, str]:
    """(likeness, span): the run of whole sentences of `paragraph` that
    reads most like `needle`, or the whole paragraph when `needle` is
    as long as it."""
    sentences = [s for s in _SENTENCE_END.split(paragraph) if s.strip()]
    want = max(1, len([s for s in _SENTENCE_END.split(needle)
                       if s.strip()]))
    best = (likeness(needle, paragraph), paragraph)
    for size in {max(1, want - 1), want, want + 1}:
        for i in range(0, max(0, len(sentences) - size) + 1):
            span = " ".join(sentences[i:i + size])
            r = likeness(needle, span)
            if r > best[0]:
                best = (r, span)
    return best


DRIFT_FLOOR = 0.5


def reconcile_forms(db: Database, manuscript: dict, relpath: str,
                    marked: str, local_text: str,
                    origin: str | None = None) -> dict:
    """Read a tab's forms against their records and the file, and say
    what is out of step. Changes nothing.

    Reports, for `relpath`:
      forms     forms in the tab with no open record
      records   open records with no form in the tab
      drifted   open records whose text no longer stands: a
                replacement's old text, or the paragraph an insertion
                follows (`anchor_text`), not found verbatim in the file
                or in the tab (forms read as their old half). Each with
                its id, origin, kind, that text, `where` it is missing
                (file, tab or both), and the paragraph of the file that
                reads most like it now (`candidate`: number, heading,
                score, the paragraph, and the closest run of sentences
                in it), or None below a `likeness` of 0.5.
    An insertion staged before anchors were kept has no anchor text and
    is not checked for drift. `origin` narrows records and drift to one
    producer (an outside caller's name, or an `origin_type`); forms with
    no record are always reported.

    Moving a drifted form is the agent's call, not this function's:
    withdraw its record and stage it again against the current text
    (`api.stage_revisions` marks it in place beside the other forms)."""
    from .revisions import _paragraphs

    lone = unpaired_forms(db, manuscript, relpath, marked or "")
    records = _open_form_records(db, manuscript, relpath)
    if origin:
        records = [r for r in records if record_origin(r) == origin]
        lone["records"] = [r for r in lone["records"]
                           if record_origin(r) == origin]
    local = _paragraphs(local_text or "")
    cores = [paragraph_core(p) for p in local]
    tab_plain = form_grammar.strip_pending(marked or "")[0]
    tab_cores = {paragraph_core(p) for p in _paragraphs(tab_plain)}
    drifted = []
    for r in records:
        old = r["proposed_old"] or ""
        meta = r["meta"]
        if old:
            text = old
            in_file = old in (local_text or "")
            in_tab = old in tab_plain
        else:
            text = meta.get("anchor_text")
            if not text:            # legacy, or the head of the tab
                continue
            in_file, in_tab = text in cores, text in tab_cores
        if in_file and in_tab:
            continue
        best = None
        for k, core in enumerate(cores, 1):
            if not core:
                continue
            score, span = (_closest_span(text, core) if old
                           else (likeness(text, core), core))
            heading = heading_above(local, k)
            key = (round(score, 6),
                   heading == (meta.get("anchor_heading") or ""))
            if best is None or key > best[0]:
                best = (key, {"number": k, "heading": heading,
                              "score": round(score, 2),
                              "paragraph": core, "span": span})
        candidate = best[1] if best and best[1]["score"] >= DRIFT_FLOOR \
            else None
        drifted.append({
            "id": r["id"], "origin": record_origin(r),
            "producer": r["origin_type"],
            "kind": "replace" if old else "insert", "text": text,
            "new": r["proposed_new"] or "",
            "heading": meta.get("anchor_heading") or "",
            "where": ("both" if not (in_file or in_tab)
                      else "file" if not in_file else "tab"),
            "candidate": candidate})
    return {
        "file": relpath,
        "forms": [{"kind": f["kind"], "old": f["old"], "new": f["new"]}
                  for f in lone["forms"]],
        "records": [{"id": r["id"], "origin": record_origin(r),
                     "kind": "replace" if r["proposed_old"] else "insert",
                     "old": r["proposed_old"] or "",
                     "new": r["proposed_new"] or ""}
                    for r in lone["records"]],
        "drifted": drifted,
        "clean": not (lone["forms"] or lone["records"] or drifted)}


def reconcile_lines(report: dict) -> list[str]:
    """`reconcile_forms`' report as plain lines for the author or an
    agent; one line when nothing is out of step."""
    rel = report["file"]
    if report["clean"]:
        return [f"{rel}: every form has its record, and nothing drifted."]

    def q(text: str) -> str:
        flat = " ".join((text or "").split())
        return "«" + (flat if len(flat) <= 80 else flat[:79] + "…") + "»"

    where = {"file": "the file", "tab": "the tab",
             "both": "the file or the tab"}
    out = []
    for f in report["forms"]:
        out.append(f"{rel}: a form in the tab has no record: "
                   f"{q(f['old'] or f['new'])} — take it out of the tab "
                   f"(keep the old text)")
    for r in report["records"]:
        out.append(f"{rel}: record {r['id']} ({r['origin']}) has no form in "
                   f"the tab: {q(r['old'] or r['new'])} — stage it again "
                   f"or withdraw it")
    for d in report["drifted"]:
        what = (f"replaces {q(d['text'])}" if d["kind"] == "replace"
                else f"adds after {q(d['text'])}")
        line = (f"{rel}: drifted: record {d['id']} ({d['origin']}) {what}, "
                f"which is no longer in {where[d['where']]}.")
        c = d["candidate"]
        if c:
            line += (f" Closest now: paragraph {c['number']}"
                     + (f" under \"{c['heading']}\"" if c["heading"] else "")
                     + f" ({c['score']:.2f}): {q(c['span'])}")
        else:
            line += " No paragraph reads close to it now."
        out.append(line)
    outside = [d for d in report["drifted"] if d.get("producer") == "external"]
    for origin in dict.fromkeys(d["origin"] for d in outside):
        ids = " ".join(f"--id {d['id']}" for d in outside
                       if d["origin"] == origin)
        out.append(f"{rel}: to move them: authorlm revise withdraw {rel} "
                   f"--origin {origin} {ids}, then stage each again against "
                   f"the text above.")
    if len(outside) < len(report["drifted"]):
        out.append(f"{rel}: a drifted form of a pass is settled by that "
                   f"pass's own resolve.")
    return out


def form_pairs_check(db: Database, manuscript: dict, service,
                     docs_service) -> dict:
    """`authorlm doctor -m <manuscript>`: every tab of one manuscript read
    back and reconciled with its records and its file
    (`reconcile_forms`): each form or record that lost its other half,
    and each record that drifted, named by file
    (nagarkar/authorllm#639). Reads the Doc; changes nothing."""
    bridge = manuscript_bridge(manuscript)
    meta = _mapping(db, manuscript)
    links = meta.get(bridge.meta_key, {})
    files = sorted(f for f, e in links.items()
                   if not f.startswith("_") and isinstance(e, dict)
                   and e.get("tab_id"))
    bad = []
    for rel in files:
        marked = tab_marked_markdown(db, manuscript, rel, service,
                                     docs_service).get("marked") or ""
        path = bridge.root / rel
        local = path.read_text(encoding="utf-8") if path.exists() else ""
        rep = reconcile_forms(db, manuscript, rel, marked, local)
        if not rep["clean"]:
            bad.append(f"{rel}: {len(rep['forms'])} form(s) with no "
                       f"record, {len(rep['records'])} record(s) with no "
                       f"form, {len(rep['drifted'])} drifted")
    name = f"forms and records ({manuscript['name']})"
    if not bad:
        return {"name": name, "ok": True, "state": "paired",
                "detail": f"every form in {len(files)} tab(s) has its "
                          f"open record, every open record its form, and "
                          f"none drifted",
                "fix": ""}
    return {"name": name, "ok": False, "state": "out of step",
            "detail": "; ".join(bad),
            "fix": "authorlm revise reconcile <file> names each one; take "
                   "a form with no record out of its tab (keep the old "
                   "text); restage or close a record with no form; "
                   "withdraw a drifted record and stage it again"}


def critique_forms_pending(db: Database, manuscript_id: str,
                           relpath: str) -> bool:
    """True when the essay still has critique pending forms in the Doc
    (threads in state 'written'). open_threads deliberately excludes
    these — critique resolve owns them — so push must check separately.

    Kept as the critique-specific predicate for callers that mean
    exactly that; the PUSH guard now uses `forms_pending`."""
    return db.one(
        "SELECT id FROM doc_threads WHERE manuscript_id = ? "
        "AND origin_type = 'critique' AND file = ? AND state = 'written' "
        "LIMIT 1",
        (manuscript_id, relpath),
    ) is not None


def _refuse_mid_rewrite(relpath: str, text: str) -> None:
    """A push makes the Doc the working copy (api._checkout_gate) — for a
    file that has no text yet, the next pull would then be the authority
    over an essay that lives only in the database.

    Two cases, both byte checks on the RAW file. `push_doc` and
    `diff_push` read the file with `path.read_text`, never through
    `read_manuscript_files`, so the canonicalization that hides pending
    forms from every observer does NOT hide them from here: without the
    second case a marked file would push its markers into the Doc.
    Byte-level rather than a database query, deliberately — it is the
    guard that survives a database that has lost the run row, and the
    state is fully described by the bytes (filter-pass design §2.3)."""
    if is_placeholder(text):
        raise LookupError(
            f"'{relpath}' is mid-rewrite: an active writeup holds it and "
            f"the file is a placeholder, not the essay. Pushing would make "
            f"the Doc the working copy for text that does not exist yet. "
            f"Finish the writeup ('write complete') or put the old essay "
            f"back ('write abandon') first.")
    if form_grammar.has_replacement(text):
        raise LookupError(
            f"'{relpath}' is mid-settle: the file on disk carries "
            f"<<old>>{{{{new}}}} pending-change forms, which are staged "
            f"proposals and not the essay. Pushing them would put the "
            f"markers in the Doc, and the next pull would overwrite the "
            f"local file and silently discard the resolve. Finalize it "
            f"('filter resolve {relpath}') or put the original text back "
            f"('filter unmark {relpath}') first.")


class DocChanged(LookupError):
    """The tab's text moved since the last push: a push would overwrite
    the Doc's side (author's ask 2026-10-26: "did not push; doc has
    changed. pull first")."""


DOC_CHANGED = "did not push; doc has changed. pull first"


def push_doc(db: Database, manuscript: dict, query: str,
             title: str | None = None, service=None,
             docs_service=None, bridge: DocBridge | None = None,
             rebuild: bool = False, guard: bool = False) -> dict:
    """Tabbed push: normalize the local file, then rebuild its tab of the
    master Doc — markdown → temp-doc import (Google owns the conversion)
    → transplant into the tab → temp deleted. Marks the file checked out.
    A tab carrying open threads or comment anchors pushes by paragraph
    diff instead, unless `rebuild` (the author accepting the orphans)."""
    import hashlib

    bridge = bridge or manuscript_bridge(manuscript)
    relpath, path = _resolve(bridge, query)
    if not rebuild:
        _refuse_overlap_early(db, manuscript, bridge, relpath, path)
    meta_now = _mapping(db, manuscript)
    links_now = meta_now.get(bridge.meta_key, {})
    if (docs_service is not None and links_now.get("_master_id")
            and (links_now.get(relpath) or {}).get("tab_title")):
        # Renamed since the last push: the guard and the paragraph diff
        # both find the tab's text by its title, so it is settled first.
        _retitle_tabs(docs_service, links_now["_master_id"], links_now)
        _save_mapping(db, manuscript, meta_now)
    margin = Margin(service, links_now.get("_master_id"))
    seen = (_refuse_doc_changed(db, manuscript, bridge, relpath, service,
                                docs_service) if guard else None)
    # The pause: <<old>>{{new}} / {{insert}} forms the author may have
    # post-edited live either in the Doc (critique) or on disk (filter).
    # open_threads only sees author_comment rows, so without this gate a
    # rebuild (or a surgical push that only guards '<<') would wipe the
    # forms — including via session-start reconcile auto-push.
    #
    # ABOVE _refuse_mid_rewrite, deliberately: when the database still
    # knows who staged the forms, the refusal can name that producer's
    # own settle verb. The byte-level check below is the SECOND guard,
    # and it is the one that survives a database that has lost the run
    # row — so the two are ordered most-informative first, and both are
    # separately reachable (filter-pass design §2.3 / F31).
    origin = forms_pending(db, manuscript["id"], relpath)
    if origin:
        remedy = _SETTLE_REMEDY.get(origin, "settle the staged edits")
        raise LookupError(
            f"'{relpath}' has {origin} pending forms — "
            f"run '{remedy.format(file=relpath)}' before pushing "
            "(a rebuild would wipe the author's post-edits)")
    _refuse_mid_rewrite(relpath, path.read_text(encoding="utf-8"))
    if rebuild:
        _refuse_rebuild_over_comments(db, manuscript, bridge, relpath,
                                      service, docs_service, margin)
    # A tab that carries comments is never rebuilt, tables or not
    # (it-cd0fb0ad59fb; the author: "any comments on that tab are not
    # lost or orphaned"). diff_push aligns each Docs table as ONE unit
    # against the export's table block, so a tab with a table pushes
    # surgically like any other. `rebuild` is the author's explicit
    # opt-in (`doc push --rebuild`) to orphan the anchors knowingly.
    # An empty tab carries no anchors to protect: a new file's first
    # push must land its content, and the paragraph diff has nothing to
    # align against (it-06cb8c2057c3).
    if not rebuild and not _tab_is_empty(
            db, manuscript, bridge, relpath, docs_service) and (
            threads_mod.open_threads(db, manuscript["id"], relpath)
            or comment_bearing(db, manuscript, bridge, relpath, service,
                               margin)):
        # Surgical path: a rebuild would orphan the open margin threads
        # AND every open comment anchor (it-77ef98f5289e), so tabs
        # carrying either push by paragraph diff instead — anchors on
        # untouched text survive by construction.
        result = diff_push(db, manuscript, relpath, service, docs_service,
                           bridge=bridge, seen=seen, margin=margin)
        meta_now = _mapping(db, manuscript)
        master = meta_now.get(bridge.meta_key, {}).get("_master_id")
        tab = (meta_now.get(bridge.meta_key, {}).get(relpath) or {}).get(
            "tab_id")
        result.update(doc_id=master, url=tab_url(master, tab),
                      created=False, locally_normalized=False)
        _stamp_pushed(db, manuscript, bridge, relpath)
        _devedit_pushed(db, manuscript, relpath)
        return result
    text = path.read_text(encoding="utf-8")
    normalized = normalize_markdown(text)
    locally_normalized = normalized != text
    if locally_normalized:
        path.write_text(normalized, encoding="utf-8")
    # Illustration embed lines are local derived machinery — the Doc
    # shows only the readable [Illustration: …] tags. The stripped text
    # is also the hashed base, so pull comparisons stay embed-free.
    normalized = strip_embed_lines(normalized)

    meta = _mapping(db, manuscript)
    created = not meta.get(bridge.meta_key, {}).get("_master_id")
    master_id = ensure_master(db, manuscript, meta, service, docs_service,
                              bridge=bridge)
    entry = meta[bridge.meta_key][relpath]
    tab_id = entry["tab_id"]

    # A strip's lines go as hard breaks, which already keep its tag lines
    # apart; spacing them out as well would add a paragraph break the file
    # does not have.
    _rewrite_tab(service, docs_service, master_id, tab_id,
                 escape_math(escape_footnotes(
                     strip_line_breaks(normalized, strip=True)
                     if is_strip_markdown(normalized)
                     else separate_tag_lines(normalized))),
                 f"authorlm-temp-{Path(relpath).stem}")
    apply_tab_spacing(docs_service, master_id, tab_id,
                      doc_spacing(manuscript))

    entry["checked_out"] = True
    # Snapshot what was pushed: pull uses it to detect two-sided edits.
    entry["pushed_hash"] = hashlib.sha256(normalized.encode()).hexdigest()[:16]
    entry["pushed_at"] = now_iso()
    _save_mapping(db, manuscript, meta)
    _devedit_pushed(db, manuscript, relpath)
    return {
        "relpath": relpath,
        "doc_id": master_id,
        "url": tab_url(master_id, tab_id),
        "created": created,
        "locally_normalized": locally_normalized,
    }


def _devedit_pushed(db: Database, manuscript: dict, relpath: str) -> None:
    """The file is on the Doc now: its accepted (or undone) developmental
    edit items stop waiting for a push, whichever road pushed it."""
    from . import devedit

    devedit.pushed_to_doc(db, manuscript["id"], relpath)


def _refuse_overlap_early(db: Database, manuscript: dict,
                          bridge: DocBridge, relpath: str,
                          path: Path) -> None:
    """The diff push's overlap stop, from the record, before any call
    to Google: a margin proposal still out in the tab ('proposed') whose
    old text lies in a paragraph the local file changed since the last
    push. The diff push finds the same overlap in the tab's markers, but
    only after reading the whole Doc several times (2026-10-30: 99
    seconds for a push that then stopped). The tab check stays the
    authority — it also sees markers the record does not know — and
    this one says nothing when the pushed base cannot be found. A form
    the author settled by hand in the Doc still reads as out until a
    pull records it, so the message says to pull."""
    from difflib import SequenceMatcher

    pending = [t for t in threads_mod.open_threads(db, manuscript["id"],
                                                   relpath)
               if t["state"] == "proposed"
               and _flat_prose(t.get("proposed_old") or "")]
    if not pending:
        return
    links = _mapping(db, manuscript).get(bridge.meta_key, {})
    entry = links.get(relpath) if isinstance(links.get(relpath), dict) else {}
    if not entry.get("pushed_hash") or not path.exists():
        return
    local = strip_embed_lines(normalize_markdown(
        path.read_text(encoding="utf-8")))
    base = find_pushed_base(db, manuscript, relpath, entry["pushed_hash"],
                            also=(local,))
    if base is None:
        return
    base_paras = [p.strip("\n") for p in _md_units(base)]
    local_paras = [p.strip("\n") for p in _md_units(local)]
    for tag, i1, i2, j1, j2 in SequenceMatcher(
            None, base_paras, local_paras, autojunk=False).get_opcodes():
        if tag == "equal":
            continue
        for t in pending:
            old = _flat_prose(t["proposed_old"])
            for i in range(i1, i2):
                para = _flat_prose(base_paras[i])
                if para and (old in para or para in old):
                    raise LookupError(
                        "diff push: the edit overlaps a pending margin "
                        "thread — settle the thread first (if you settled "
                        "it in the Doc, 'doc pull' records that) "
                        f"[{tag} {i1}:{i2} thread={t['origin_id']} "
                        f"local={local_paras[j1:j2]!r}]")


def _refuse_rebuild_over_comments(db: Database, manuscript: dict,
                                  bridge: DocBridge, relpath: str,
                                  service, docs_service,
                                  margin: "Margin | None" = None) -> None:
    """A rebuild replaces the whole tab and orphans every comment anchored
    in it, so it is refused while any open comment's quote is in the tab
    (2026-10-26: four comments on read-again.md were orphaned by two
    rebuilds run after a "tab structure and export disagree" error, the
    rebuilding session believing the tab had none). Resolve or settle
    those comments first. A tab that cannot be read is refused too: the
    side that cannot destroy the margin is the safe one."""
    links = _mapping(db, manuscript).get(bridge.meta_key, {})
    entry = links.get(relpath) if isinstance(links.get(relpath), dict) else {}
    master_id = links.get("_master_id")
    if not (master_id and entry.get("tab_id")):
        return
    try:
        tab = fetch_tab_markdown(service, docs_service, master_id, links,
                                 bridge, relpath, db)
    except Exception as err:  # noqa: BLE001 — unknown margin: refuse
        raise LookupError(f"{relpath}: rebuild refused — the tab could not "
                          f"be read to check its comments ({err})") from err
    text = _flat_prose(tab or "")
    anchored = [c for c in _open_comment_anchors(db, manuscript, service,
                                                 master_id, margin)
                if _flat_prose(c["quoted"]) and _flat_prose(c["quoted"]) in text]
    if anchored:
        lines = "; ".join(f"[{c['comment_id']}] «{clamp(c['quoted'], 40)}» "
                          f"{clamp(c['content'], 60)}" for c in anchored)
        raise LookupError(
            f"{relpath}: rebuild refused — {len(anchored)} open comment(s) "
            f"anchor in this tab and a rebuild would orphan them: {lines}. "
            "Settle or resolve them (doc resolve-comments <id>) first.")


def _refuse_doc_changed(db: Database, manuscript: dict, bridge: DocBridge,
                        relpath: str, service, docs_service) -> dict | None:
    """`guard=True` (the author's `doc push`, and the audiobook page's
    Push): read the tab and refuse when its text moved since the last
    push, on its own or on both sides. A push overwrites the tab with the
    local file, so it would otherwise drop those Doc edits silently. A
    file with no tab yet, or never pushed, has nothing to lose. Internal
    callers that push right after settling forms in the tab leave the
    guard off: their tab differs from the base by design.

    Returns what it read, {tab, revision}, for diff_push to reuse in
    place of a second whole-Doc export (2026-10-27: three exports at
    about 21 seconds each made one tab's push take 88). When the Doc's
    revision id is still the one this tab's last push left (`doc_rev`),
    nobody has edited the Doc since, so the tab is the pushed base and
    no export is read at all."""
    links = _mapping(db, manuscript).get(bridge.meta_key, {})
    entry = links.get(relpath) if isinstance(links.get(relpath), dict) else {}
    if not (links.get("_master_id") and entry.get("tab_id")
            and entry.get("pushed_hash")):
        return None
    revision = doc_revision(docs_service, links["_master_id"])
    if revision and entry.get("doc_rev") == revision:
        _, path = _resolve(bridge, relpath)
        local = strip_embed_lines(path.read_text(encoding="utf-8")
                                  if path.exists() else "")
        base = find_pushed_base(db, manuscript, relpath,
                                entry["pushed_hash"], also=(local,))
        if base is not None:
            return {"tab": base, "revision": revision}
    view = doc_three_way(db, manuscript, relpath, service, docs_service,
                         bridge=bridge)
    seen = ({"tab": view["tab"], "revision": view["revision"]}
            if view.get("tab") is not None and view.get("revision")
            else None)
    if view["state"] not in ("doc_ahead", "conflict"):
        return seen
    # A file the Doc's edits were already merged into (`doc merge`, then
    # the draft copied over the file) pushes: merging the Doc into it
    # again changes nothing, so nothing of the Doc's would be lost.
    if view["base"] is not None:
        merged, conflicts = merge3(view["local"], view["base"], view["doc"],
                                   relpath)
        if not conflicts and merged == view["local"]:
            return seen
        # A conflict settled by hand, with a local edit right beside one
        # of the Doc's (2026-10-26, bind-again.md: the Doc's paragraph
        # taken, the clip line under it changed): git's merge calls the
        # adjacent hunks a conflict though nothing of the Doc's is lost.
        if _holds_doc_edits(view["local"], view["base"], view["doc"]):
            return seen
    raise DocChanged(f"{relpath}: {DOC_CHANGED}")


def _holds_doc_edits(local: str, base: str, doc: str) -> bool:
    """True when every edit the Doc made since the base is already in
    the local file: each non-blank line the Doc added appears at least
    as often locally as in the Doc, and each non-blank line the Doc
    removed does not still appear more often locally than in the Doc.
    Blank lines are not counted. Counts matter — a repeated line the
    Doc added (or deleted) once is not "held" just because another copy
    remains elsewhere (2026-10-27). Order matters too: a Doc-only
    paragraph reorder leaves the bag of lines unchanged, and a push that
    treated that as held wrote the local order back over the tab
    (2026-11-01). Shared lines must keep the Doc's relative order in
    the local file. A push of such a file loses nothing of the Doc's."""
    from collections import Counter

    def counts(text: str) -> Counter:
        return Counter(line for line in text.splitlines() if line.strip())

    def nonblank(text: str) -> list[str]:
        return [line for line in text.splitlines() if line.strip()]

    def projection(seq: list[str], bag: Counter) -> list[str]:
        have = Counter(bag)
        out: list[str] = []
        for line in seq:
            if have[line] > 0:
                out.append(line)
                have[line] -= 1
        return out

    base_c, doc_c, local_c = counts(base), counts(doc), counts(local)
    for line in set(base_c) | set(doc_c):
        b, d, loc = base_c[line], doc_c[line], local_c[line]
        if d > b and loc < d:
            return False
        if d < b and loc > d:
            return False
    # Same bag of shared lines in a different order is a Doc edit the
    # counts above do not see (paragraph reorder in the tab).
    common = doc_c & local_c
    return projection(nonblank(doc), common) == projection(
        nonblank(local), common)


def unchanged_since_push(db: Database, manuscript: dict, query: str,
                         bridge: "DocBridge | None" = None) -> bool:
    """True when the file's text is what was last pushed to its tab
    (the same normalized, embed-free hash push records). Local only, no
    call to Google: the audiobook page's Push skips such files, so one
    edited paragraph does not send every file of its chapter
    (2026-10-26: seven recap files, ten minutes, for one changed line)."""
    import hashlib

    bridge = bridge or manuscript_bridge(manuscript)
    relpath, path = _resolve(bridge, query)
    entry = (_mapping(db, manuscript).get(bridge.meta_key, {}).get(relpath)
             or {})
    if not (isinstance(entry, dict) and entry.get("pushed_hash")
            and path.exists()):
        return False
    text = strip_embed_lines(normalize_markdown(path.read_text(encoding="utf-8")))
    return hashlib.sha256(text.encode()).hexdigest()[:16] == entry["pushed_hash"]


def has_pushed_tab(db: Database, manuscript: dict, relpath: str,
                   bridge: "DocBridge | None" = None) -> bool:
    """True when the file has a tab in the master Doc that was pushed at
    least once: the files `doc_side_state` reads Google for. Local only;
    a caller asks this first so a manuscript with no Doc never needs
    Google's credentials."""
    bridge = bridge or manuscript_bridge(manuscript)
    links = _mapping(db, manuscript).get(bridge.meta_key, {})
    entry = links.get(relpath) if isinstance(links.get(relpath), dict) else {}
    return bool(links.get("_master_id") and entry.get("tab_id")
                and entry.get("pushed_hash"))


def doc_side_state(db: Database, manuscript: dict, query: str, service,
                   docs_service, bridge: "DocBridge | None" = None) -> dict:
    """Has the Doc side of one file moved since its last push or pull?
    The audiobook page asks after each saved edit, to push on its own
    when it has not (2026-11-12). Returns {relpath, state, fast}: state
    is doc_three_way's (unchanged | local_ahead | doc_ahead | conflict),
    or "unlinked" for a file with no tab or never pushed.

    The cheap way first: Google moves the master Doc's revision id on
    any edit to any tab, so it is not per tab on its own, but `doc_rev`
    is. It records the revision at which this tab was seen to hold its
    pushed base (a diff push's read-back, a pull, or this check). While
    the Doc still stands at that revision, nobody has edited any tab,
    so the tab is the base and the state is decided from the local file
    with one small read of Google. Otherwise the tab is read
    (doc_three_way) and, when it still holds the base, the revision it
    was read at is recorded so the next check is the cheap one."""
    bridge = bridge or manuscript_bridge(manuscript)
    relpath, path = _resolve(bridge, query)
    links = _mapping(db, manuscript).get(bridge.meta_key, {})
    entry = links.get(relpath) if isinstance(links.get(relpath), dict) else {}
    master_id = links.get("_master_id")
    if not (master_id and entry.get("tab_id") and entry.get("pushed_hash")):
        return {"relpath": relpath, "state": "unlinked", "fast": True}
    revision = doc_revision(docs_service, master_id)
    if revision and entry.get("doc_rev") == revision:
        local = strip_embed_lines(path.read_text(encoding="utf-8")
                                  if path.exists() else "")
        if find_pushed_base(db, manuscript, relpath, entry["pushed_hash"],
                            also=(local,)) is not None:
            same = unchanged_since_push(db, manuscript, relpath, bridge=bridge)
            return {"relpath": relpath, "fast": True,
                    "state": "unchanged" if same else "local_ahead"}
    view = doc_three_way(db, manuscript, relpath, service, docs_service,
                         bridge=bridge)
    if (view["state"] in ("unchanged", "local_ahead") and view.get("revision")
            and view["tab"] == view["doc"]
            and text_hash(view["doc"]) == view["base_hash"]):
        # The revision was read before the tab, so the tab is at least
        # that new: recording it can only make a later check miss the
        # cheap way, never pass it wrongly.
        _keep_pushed(db, manuscript, view["doc"])
        meta = _mapping(db, manuscript)
        now = meta.get(bridge.meta_key, {}).get(relpath)
        if isinstance(now, dict) and now.get("pushed_hash") == view["base_hash"]:
            now["doc_rev"] = view["revision"]
            _save_mapping(db, manuscript, meta)
    return {"relpath": relpath, "state": view["state"], "fast": False}


def _stamp_pushed(db: Database, manuscript: dict, bridge: DocBridge,
                  relpath: str) -> None:
    """Record when the author's push last landed this tab (`pushed_at`,
    read by the audiobook page's "pushed <when>" line, 2026-10-26). Only
    `push_doc` stamps it: reconcile and the critique/filter writers move
    `pushed_hash` without being a push the author asked for."""
    meta = _mapping(db, manuscript)
    entry = meta.get(bridge.meta_key, {}).get(relpath)
    if isinstance(entry, dict):
        entry["pushed_at"] = now_iso()
        _save_mapping(db, manuscript, meta)


def pushed_at(db: Database, manuscript: dict, relpaths: list[str]) -> str | None:
    """The newest `pushed_at` among `relpaths`, or None when none of them
    has been pushed by `push_doc` since the stamp exists."""
    status = doc_status(db, manuscript)
    stamps = [e.get("pushed_at") for r in relpaths
              if isinstance((e := status.get(r)), dict) and e.get("pushed_at")]
    return max(stamps) if stamps else None


def _sidecar_would_be_emptied(relpath: str, incoming: str,
                              current: str) -> bool:
    """True when writing `incoming` over a sidecar would drop every row
    it has. Deterministic, and it consults the sidecar's OWN parser
    rather than counting lines: what matters is whether the rows survive
    the round trip, not whether the bytes look like a table."""
    from . import pronunciations as pron

    # Scoped to the DICTIONARY by name, not to sidecars in general: this
    # guard consults the pronunciation parser, and a second sidecar whose
    # rows that parser cannot read would be judged empty on every push.
    if relpath != pron.FILENAME:
        return False

    if not (current or "").strip():
        return False
    return bool(pron.parse(current)[0]) and not pron.parse(incoming)[0]


def strip_would_be_lost(incoming: str, current: str) -> bool:
    """True when writing the Doc's `incoming` over a comic strip file would
    lose its structure: the strip block gone, fewer panels, or a panel
    whose lines all vanished. That is what an export that ran a panel's
    lines together into one paragraph looks like, and it is a loss, not an
    edit: panels and lines are added and removed in the strip editor,
    which keeps the balloon layout keyed to them. A changed word, or a
    line added or removed inside a panel that keeps lines, is an edit and
    passes."""
    from . import comic
    if not comic.is_strip_text(current or ""):
        return False
    if not comic.is_strip_text(incoming or ""):
        return True
    before, after = comic.shape(current), comic.shape(incoming)
    if len(after) < len(before):
        return True
    return any(lines and not dict(after).get(key)
               for key, lines in before)


def classify_tabs(tabs: list[tuple[str, str]], links: dict,
                  local_files: set[str]) -> dict:
    """Classify the master Doc's tabs against the mapping. The stable key is
    the tab ID (permanent, survives renames); titles are display names.

    - known id, changed title      → renamed (`carry_tab_renames` left it)
    - unknown id, '*.md' title, no local file or link → adopted (new essay)
    - unknown id, '*.md' title, existing file/link    → readopted (relink;
      content drift is the author's call — no push-base survives a relink)
    - unknown id, title duplicating a LIVE mapped tab → ambiguous (a hand-made
      duplicate; relinking would hijack the real tab's mapping)
    - manifest / obsolete Reader-load (`manifest.md`) / non-.md titles → ignored
    """
    from collections import Counter

    known_ids = {e["tab_id"]: f for f, e in links.items()
                 if isinstance(e, dict) and e.get("tab_id")}
    doc_ids = {tid for tid, _ in tabs}
    unknown_title_counts = Counter(
        title for tid, title in tabs if tid not in known_ids)
    out: dict = {"adopted": [], "readopted": [], "renamed": [],
                 "ignored": [], "ambiguous": []}
    for tid, title in tabs:
        if tid in known_ids:
            if title != known_ids[tid]:
                out["renamed"].append((known_ids[tid], title))
            continue
        # Inventory tab, and the pre-2026-10-19 Reader-load tab title
        # (`manifest.md`): never an essay. Without this, a leftover Doc
        # tab is adopted and rewrite_toc_from_doc writes it into toc.toml.
        if (title == MANIFEST_TITLE or title == OLD_READER_LOAD_TITLE
                or not title.endswith(".md")):
            out["ignored"].append(title)
            continue
        entry = links.get(title)
        if isinstance(entry, dict) and entry.get("tab_id") in doc_ids:
            out["ambiguous"].append(title)   # duplicate of a live mapped tab
            continue
        if unknown_title_counts[title] > 1:
            out["ambiguous"].append(title)   # two unknown tabs, same name
            continue
        if title in links or title in local_files:
            out["readopted"].append((title, tid))
        else:
            out["adopted"].append((title, tid))
    return out


def walk_tabs(tabs: list, tab_props: list, doc_pairs: list,
              parent_md: str | None = None) -> None:
    """DFS over the Doc's tab tree. Fills tab_props with (tabId, title) for
    every tab, and doc_pairs with (title, parent-md-title) for '*.md' tabs —
    a non-md tab is transparent to hierarchy (its md ancestor passes
    through), so scratch tabs can nest anywhere without entering the TOC."""
    for t in tabs:
        p = t.get("tabProperties", {})
        tid, title = p.get("tabId"), p.get("title", "")
        tab_props.append((tid, title))
        if title.endswith(".md"):
            doc_pairs.append((title, parent_md))
            child_md = title
        else:
            child_md = parent_md
        walk_tabs(t.get("childTabs", []), tab_props, doc_pairs, child_md)


def classify_structure(doc_pairs: list, local_pairs: list,
                       base_pairs: list | None) -> str:
    """Three-way state of the TOC↔tab-tree sync, on DFS (name, parent)
    pairs: insync | doc_moved (rewrite toc.toml) | local_moved (push
    repositions tabs) | conflict (both moved) | unsynced (no base and the
    sides disagree beyond pure additions)."""
    if doc_pairs == local_pairs:
        return "insync"
    if base_pairs is None:
        # Doc-side pure additions (adopted tabs) are safe to apply even
        # without a base: the common part must agree exactly.
        local_names = {n for n, _ in local_pairs}
        doc_common = [(n, p if p in local_names else None)
                      for n, p in doc_pairs if n in local_names]
        return "doc_moved" if doc_common == local_pairs else "unsynced"
    if local_pairs == base_pairs:
        return "doc_moved"
    if doc_pairs == base_pairs:
        return "local_moved"
    return "conflict"


def rewrite_toc_from_doc(manuscript: dict, doc_pairs: list,
                         local_tree: list) -> list:
    """Rewrite toc.toml to the Doc's tab structure. Entries with no tab
    (never-pushed local files) are preserved after their previous
    predecessor; per-file attributes (matter) ride through unchanged.
    Returns the new (name, depth) tree."""
    from .structure import (TOC_FILENAME, is_outside, is_sidecar,
                            parents_to_tree, serialize_toc_tree, toc_attrs,
                            toc_outside)

    # SIDECAR GUARD 3 of 3 (§15.22 §2.5 row 25), and the one that does the
    # most damage if it is missing: writing `pronunciations.md` into
    # toc.toml makes it a CHAPTER, at which point every exclusion in
    # §2.5 unravels at once — it enters the reading order, the concept
    # scan mines it, and it ships inside the book. Guarded here as well
    # as at both call sites, because this function writes the file and a
    # guard on the caller is a guard on the caller.
    toc_path = Path(manuscript["path"]) / TOC_FILENAME
    toc_text = (toc_path.read_text(encoding="utf-8")
                if toc_path.exists() else "")
    outside = toc_outside(toc_text)
    # Sidecars, and the retired Reader-load filename, must never become
    # chapters — a leftover Doc `manifest.md` tab would otherwise ship
    # inside the book after a doc_moved pull.
    doc_pairs = [(n, p) for n, p in doc_pairs
                 if not is_sidecar(n) and n != OLD_READER_LOAD_TITLE
                 and not is_outside(n, outside)]
    tabbed = {n for n, _ in doc_pairs}
    new_tree = parents_to_tree(doc_pairs)
    old_names = [n for n, _ in local_tree]
    for i, (name, depth) in enumerate(local_tree):
        if name in tabbed:
            continue
        pred = next((old_names[j] for j in range(i - 1, -1, -1)
                     if old_names[j] in tabbed), None)
        pos = (next((k + 1 for k, (n, _) in enumerate(new_tree)
                     if n == pred), 0) if pred else 0)
        new_tree.insert(pos, (name, depth))
    attrs = toc_attrs(toc_text) if toc_text else {}
    toc_path.write_text(serialize_toc_tree(new_tree, attrs, outside),
                        encoding="utf-8")
    return new_tree


def _toc_listed_view(doc_pairs: list, desired: list,
                     base: list | None) -> tuple[list, list | None]:
    """The push side's view of the tab tree: only the tabs toc.toml
    lists. A tab toc.toml does not list (a file pushed before it had an
    entry, or one retired locally whose tab remains) has no place a push
    could move it to; it is the pull's to adopt. Counting it made every
    push report a two-sided conflict, because no push could ever bring
    the Doc and toc.toml into agreement (SpiritualHindu, 2026-10-25).
    A file new since the base whose tab a push appended is no author
    move either: it joins the base at the Doc's position, so the push
    then moves it to its toc.toml place.

    Applies only when every unlisted tab trails the listed ones, so the
    sibling indexes a move uses are unchanged; otherwise the full tree
    is compared, as before."""
    listed = {n for n, _ in desired}
    positions = [i for i, (n, _) in enumerate(doc_pairs) if n in listed]
    unlisted = [i for i, (n, _) in enumerate(doc_pairs) if n not in listed]
    if unlisted and positions and min(unlisted) < max(positions):
        return doc_pairs, base
    view = [(n, p if p in listed else None)
            for n, p in doc_pairs if n in listed]
    if base is None:
        return view, None
    in_base = {n for n, _ in base}
    base_view = ([(n, p if p in listed else None)
                  for n, p in base if n in listed]
                 + [x for x in view if x[0] not in in_base])
    return view, base_view


def sync_tab_structure(db: Database, manuscript: dict, docs_service) -> dict:
    """Push direction of the TOC↔tab sync: reposition/re-parent the master
    Doc's tabs to match toc.toml. Applies only when the Doc side hasn't
    moved since the last sync (local_moved / insync); a doc-side change
    means 'pull first'."""
    from .structure import (TOC_FILENAME, is_outside, is_sidecar,
                            parse_toc_tree, toc_outside, tree_to_parents)

    meta = _mapping(db, manuscript)
    links = meta.get("gdocs", {})
    master_id = links.get("_master_id")
    if not master_id:
        return {"skipped": "no master doc"}
    toc_path = Path(manuscript["path"]) / TOC_FILENAME
    if not toc_path.exists():
        return {"skipped": "no toc.toml"}
    tab_props: list = []
    doc_pairs: list = []
    doc = master_doc(docs_service, master_id)
    walk_tabs(doc.get("tabs", []), tab_props, doc_pairs)
    linked = {f for f, e in links.items()
              if not f.startswith("_") and isinstance(e, dict)
              and e.get("tab_id")}
    # SIDECAR GUARD 1 of 3 (§15.22 §2.5 row 23). `linked` contains the
    # dictionary — it has a tab — and `parse_toc_tree` never can, because
    # a sidecar is not in the reading order. Comparing a doc list that
    # holds it against a desired list that cannot would be a PERMANENT
    # `unsynced`, and tab-order sync would stop working the day the
    # dictionary first appeared.
    outside = toc_outside(toc_path.read_text(encoding="utf-8"))
    doc_pairs = [(n, p if p in linked else None)
                 for n, p in doc_pairs if n in linked and not is_sidecar(n)
                 and n != OLD_READER_LOAD_TITLE
                 and not is_outside(n, outside)]
    desired = [(n, p if p in linked else None)
               for n, p in tree_to_parents(parse_toc_tree(
                   toc_path.read_text(encoding="utf-8")))
               if n in linked and not is_sidecar(n)
               and n != OLD_READER_LOAD_TITLE]
    base = ([tuple(x) for x in links["_tab_structure"]]
            if links.get("_tab_structure") else None)
    doc_pairs, base = _toc_listed_view(doc_pairs, desired, base)
    state = classify_structure(doc_pairs, desired, base)
    if state == "insync":
        links["_tab_structure"] = [list(x) for x in doc_pairs]
        _save_mapping(db, manuscript, meta)
        return {"insync": True}
    if state not in ("local_moved", "unsynced"):
        return {"skipped": f"Doc tab order also changed ({state}) — "
                           "pull first"}
    tid_of = {f: links[f]["tab_id"] for f in linked}
    current_parent = dict(doc_pairs)
    # Current sibling index per parent, from the walk's document order.
    current_index: dict = {}
    seen_per_parent: dict = {}
    for name, parent in doc_pairs:
        current_index[name] = seen_per_parent.get(parent, 0)
        seen_per_parent[parent] = current_index[name] + 1
    # One move per API call, placing each tab at its final slot in desired
    # DFS order — batched tab moves 500 on the server, the same semantics
    # problem next_tab_move solves for whole-tab ordering.
    moved = 0
    sibling_index: dict = {}
    for name, parent in desired:
        idx = sibling_index.get(parent, 0)
        sibling_index[parent] = idx + 1
        parent_changed = current_parent.get(name) != parent
        if not parent_changed and current_index.get(name) == idx:
            continue  # already in place
        props: dict = {"tabId": tid_of[name], "index": idx}
        fields = "index"
        if parent_changed:
            props["parentTabId"] = tid_of.get(parent, "")
            fields = "index,parentTabId"
        try:
            _execute(docs_service.documents().batchUpdate(
                documentId=master_id,
                body={"requests": [{"updateDocumentTabProperties": {
                    "tabProperties": props, "fields": fields}}]},
            ))
        except Exception:
            # Live finding 2026-08-05 (verified by matrix test): the Docs
            # API 500s on ALL property updates to ROOT-LEVEL tabs — index,
            # parentTabId, even iconEmoji — while nested tabs accept every
            # operation. Children are irrelevant. Root-tab order therefore
            # needs a human drag in the Doc UI; the next pull records it.
            is_root = parent is None
            hint = ("Google's API rejects updates to root-level tabs "
                    f"(server 500) — drag '{name}' into place in the Doc, "
                    "then pull" if is_root else "rerun push")
            return {"skipped": f"tab move failed at {name}: {hint}",
                    "moved": moved}
        moved += 1
    links["_tab_structure"] = [list(x) for x in desired]
    _save_mapping(db, manuscript, meta)
    return {"moved": moved}


def text_hash(text: str) -> str:
    """The base hash a mapping's `pushed_hash` records: the first 16 hex
    digits of the text's sha256."""
    import hashlib

    return hashlib.sha256(text.encode()).hexdigest()[:16]


def three_way(tab_text: str, local_text: str, base_hash: str | None) -> str:
    """Classify a pull target by the three-way state (agreed base / local /
    tab). 'conflict' only when BOTH sides moved off the base — a tab that
    still matches the base is merely stale ('local_ahead'), never a
    conflict. No recorded base and drift → 'changed' (the Doc wins, the
    historical behavior; local stays in version history)."""
    if tab_text == local_text:
        return "unchanged"
    if not base_hash:
        return "changed"
    if text_hash(local_text) == base_hash:
        return "changed"       # only the tab moved — safe to pull
    if text_hash(tab_text) == base_hash:
        return "local_ahead"   # only local moved — keep local, tab is stale
    return "conflict"


def _tab_boundaries(links: dict, bridge: "DocBridge", docs_service,
                    master_id: str) -> tuple[set, list[str], dict[str, TabAnchor]]:
    """The split boundaries and live tab order pull_doc and diff_push
    use: every live tab title (not only mapped essay files), the
    manifest and illustrations tabs, and mapped prompt tabs (it-x7-2)."""
    mapped = mapped_files(links, bridge.root)
    pmapped = prompt_links(links) if bridge.meta_key == "gdocs" else {}
    tab_props: list[tuple[str, str]] = []
    tab_doc = master_doc(docs_service, master_id)
    walk_tabs(tab_doc.get("tabs", []), tab_props, [])
    known = set(mapped) | {MANIFEST_TITLE} | {ILLUS_TAB_TITLE} | set(pmapped)
    titles = {t for _, t in tab_props if t}
    return known | titles, [t for _, t in tab_props if t], tab_anchors(tab_doc)


def doc_revision(docs_service, master_id: str) -> str | None:
    """The master Doc's revision id, read without its content. Google
    changes it on every edit to any tab. None when it cannot be read,
    which callers treat as "changed": the safe side."""
    try:
        got = _execute(docs_service.documents().get(
            documentId=master_id, fields="revisionId"))
    except Exception:  # noqa: BLE001 — unknown revision: read the tab
        return None
    return got.get("revisionId") if isinstance(got, dict) else None


# What the master Doc's full reads ask for: every field any reader of
# them uses (tab ids, titles and nesting; each element's index range;
# paragraph text, rules and named style; the spacing apply_tab_spacing
# compares; table cells), and nothing else — the full read was 8.6 MB
# on SMSTTD (2026-10-30). Google nests tabs three deep; this asks four.
# A reader that needs a new field adds it here, or it comes back
# missing.
_PARA_FIELDS = ("startIndex,endIndex,paragraph(elements(startIndex,endIndex,"
                "textRun/content,horizontalRule),paragraphStyle("
                "namedStyleType,lineSpacing,spaceAbove,spaceBelow))")
_TAB_FIELDS = (f"tabProperties,documentTab(body(content({_PARA_FIELDS},"
               f"table(tableRows(tableCells(content({_PARA_FIELDS})))))))")
MASTER_FIELDS = ("revisionId,tabs(" + _TAB_FIELDS + ",childTabs("
                 + _TAB_FIELDS + ",childTabs(" + _TAB_FIELDS + ",childTabs("
                 + _TAB_FIELDS + "))))")

# The master Doc as last read, per Docs service and Doc: its full read
# and its markdown export, each with the revision it was read at. A
# reuse first asks Google for the revision (`doc_revision`, a fraction
# of a second against seconds for a full read and twenty for an
# export) and stands only when it has not moved, so an edit anywhere in
# the Doc, the author's or this process's own, means a fresh read.
# Profiles of 2026-10-30: one push exported the whole Doc four times at
# one revision, and a stage made twenty full reads.
_READS: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()


def _reads(docs_service, master_id: str) -> dict:
    """This service's memo for one Doc; a throwaway dict when the
    service cannot be remembered (None, or not weak-referenceable)."""
    try:
        return _READS.setdefault(docs_service, {}).setdefault(master_id, {})
    except TypeError:
        return {}


def master_doc(docs_service, master_id: str) -> dict:
    """The master Doc's tabs and content (MASTER_FIELDS), read once per
    revision. Read-only for callers: the same dict is handed to every
    reader at that revision."""
    memo = _reads(docs_service, master_id)
    held = memo.get("doc")
    if held is not None and doc_revision(docs_service, master_id) == \
            held.get("revisionId"):
        return held
    doc = _execute(docs_service.documents().get(
        documentId=master_id, includeTabsContent=True,
        fields=MASTER_FIELDS))
    if isinstance(doc, dict) and doc.get("revisionId"):
        memo["doc"] = doc
    else:
        memo.pop("doc", None)
    return doc


def _export_cache_path(db: "Database | None", master_id: str) -> Path | None:
    if db is None or not getattr(db, "path", None):
        return None
    return Path(db.path).parent / "doc_cache" / f"{master_id}.json"


def _disk_export(db, master_id: str, revision: str) -> str | None:
    """The export a process before this one read at `revision`, kept
    beside the database; None when there is none at that revision."""
    path = _export_cache_path(db, master_id)
    if path is None or not path.exists():
        return None
    try:
        kept = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if kept.get("revision") == revision and isinstance(kept.get("export"),
                                                       str):
        return kept["export"]
    return None


def _keep_export(db, master_id: str, revision: str, text: str) -> None:
    path = _export_cache_path(db, master_id)
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"revision": revision, "export": text}),
                       encoding="utf-8")
        tmp.replace(path)
    except OSError:
        pass  # the disk copy only saves time; the read stands without it


def master_export(service, docs_service, master_id: str,
                  db: "Database | None" = None) -> str:
    """The whole master Doc as markdown (the export's text, decoded, not
    yet unescaped), exported once per revision: from this process's
    memo, else from the copy an earlier process kept beside the
    database (`db`), else from Google. An export is kept only when the
    revision read just before it is still the revision just after, so
    the text kept is the text of the revision it is filed under."""
    revision = (doc_revision(docs_service, master_id)
                if docs_service is not None else None)
    memo = _reads(docs_service, master_id)
    if revision:
        if memo.get("export_rev") == revision:
            return memo["export"]
        kept = _disk_export(db, master_id, revision)
        if kept is not None:
            memo.update(export_rev=revision, export=kept)
            return kept
    data = _execute(service.files().export(
        fileId=master_id, mimeType=MARKDOWN_MIME))
    text = data.decode("utf-8") if isinstance(data, bytes) else str(data)
    if revision and doc_revision(docs_service, master_id) == revision:
        memo.update(export_rev=revision, export=text)
        _keep_export(db, master_id, revision, text)
    return text


def fetch_tab_markdown(service, docs_service, master_id: str, links: dict,
                       bridge: "DocBridge", relpath: str,
                       db: "Database | None" = None) -> str | None:
    """`relpath`'s tab as normalized markdown, split out of the whole-Doc
    export exactly as pull_doc splits it; None when the export has no
    section for it."""
    boundaries, order, anchors = _tab_boundaries(links, bridge, docs_service,
                                        master_id)
    whole = unescape_export_math(
        master_export(service, docs_service, master_id, db))
    sections = split_tabbed_export(whole, boundaries, order=order,
                                   anchors=anchors)
    if relpath not in sections:
        return None
    return normalize_markdown(sections[relpath])


def _pushed_dir(db: Database, manuscript: dict) -> Path:
    """Where pushes keep the text they left in a tab, one file per text
    named by its hash, beside the database: the guard's revision check
    needs the base text, and snapshots do not always hold it."""
    return Path(db.path).parent / "pushed" / str(manuscript["id"])


def _keep_pushed(db: Database, manuscript: dict, text: str) -> None:
    folder = _pushed_dir(db, manuscript)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{text_hash(text)}.md").write_text(text, encoding="utf-8")


def find_pushed_base(db: Database, manuscript: dict, relpath: str,
                     base_hash: str | None,
                     also: tuple = ()) -> str | None:
    """The text whose hash is `base_hash`: one of `also` (the current
    sides — a side that never moved IS the base), else the newest
    collected version of `relpath` that hashes to it, raw or
    in the bridge's canonical form (normalized, embed-free)."""
    if not base_hash:
        return None
    for text in also:
        if text is not None and text_hash(text) == base_hash:
            return text
    kept = _pushed_dir(db, manuscript) / f"{base_hash}.md"
    if kept.exists():
        text = kept.read_text(encoding="utf-8")
        if text_hash(text) == base_hash:
            return text
    # A snapshot holds the file under the name it had then: read each
    # name the document has carried, the current one first.
    from . import revisions
    from .docs import names_of

    # Equal hashes are equal texts: each distinct text is read once.
    seen: set[str] = set()
    for name in names_of(db, manuscript["id"], relpath):
        for _number, digest in revisions.file_history(db, manuscript["id"],
                                                      name):
            if digest in seen:
                continue
            seen.add(digest)
            raw = revisions.text_of(db, digest)
            if not raw:
                continue
            normalized = normalize_markdown(raw)
            for text in (strip_embed_lines(normalized), normalized,
                         strip_embed_lines(raw), raw):
                if text_hash(text) == base_hash:
                    return text
    return None


def doc_three_way(db: Database, manuscript: dict, query: str, service,
                  docs_service, bridge: "DocBridge | None" = None) -> dict:
    """Read-only three-way view of one file: the Doc side (its tab, read
    the way pull_doc reads it), the local side (embed-free), and the last
    pushed base (the text hashing to the mapping's `pushed_hash`). Writes
    nothing. Returns {relpath, state (unchanged | local_ahead | doc_ahead
    | conflict), base_hash, base (None when not found), doc, local}."""
    bridge = bridge or manuscript_bridge(manuscript)
    relpath, path = _resolve(bridge, query)
    links = _mapping(db, manuscript).get(bridge.meta_key, {})
    master_id = links.get("_master_id")
    entry = links.get(relpath) if isinstance(links.get(relpath), dict) else {}
    if not (master_id and entry.get("tab_id")):
        raise LookupError(f"'{relpath}' has no tab in the master Doc. "
                          f"authorlm doc push {relpath}")
    revision = doc_revision(docs_service, master_id)
    tab = fetch_tab_markdown(service, docs_service, master_id, links,
                             bridge, relpath, db)
    if tab is None:
        raise LookupError(f"the Doc export has no section for '{relpath}' "
                          "(was its tab renamed?). authorlm doc list")
    doc, _ = form_grammar.strip_pending(tab)
    local = strip_embed_lines(path.read_text(encoding="utf-8")
                              if path.exists() else "")
    base_hash = entry.get("pushed_hash")
    state = three_way(doc, local, base_hash)
    return {"relpath": relpath,
            "state": "doc_ahead" if state == "changed" else state,
            "base_hash": base_hash,
            "base": find_pushed_base(db, manuscript, relpath, base_hash,
                                     also=(local, doc)),
            "doc": doc, "local": local, "tab": tab, "revision": revision}


def unified(a: str, b: str, from_name: str, to_name: str) -> str:
    """A unified diff of two texts, '' when they are equal."""
    import difflib

    return "\n".join(difflib.unified_diff(
        a.splitlines(), b.splitlines(), fromfile=from_name,
        tofile=to_name, lineterm=""))


def merge3(local: str, base: str, doc: str,
           relpath: str = "", diff3: bool = False) -> tuple[str, list[int]]:
    """`git merge-file -p` of local and doc against base (labels
    local/base/doc): the merged text and the line of each conflict
    region's '<<<<<<< local' marker. `diff3` adds each region's base
    lines after a '||||||| base' marker (the Merge forms page's
    Conflicts cards show all three)."""
    import subprocess
    import tempfile

    with tempfile.TemporaryDirectory(prefix="authorlm-merge-") as tmp:
        names = {}
        for side, text in (("local", local), ("base", base), ("doc", doc)):
            names[side] = Path(tmp) / side
            names[side].write_text(text, encoding="utf-8")
        try:
            run = subprocess.run(
                ["git", "merge-file", "-p", *(["--diff3"] if diff3 else []),
                 "-L", "local", "-L", "base",
                 "-L", "doc", str(names["local"]), str(names["base"]),
                 str(names["doc"])],
                capture_output=True, text=True)
        except FileNotFoundError:
            raise LookupError("git is not installed and doc merge shells "
                              "out to 'git merge-file'. xcode-select "
                              "--install") from None
    if run.returncode < 0 or run.returncode > 127:
        raise LookupError(f"git merge-file failed ({run.stderr.strip()}). "
                          f"authorlm doc diff {relpath}")
    merged = run.stdout
    return merged, [i for i, line in enumerate(merged.splitlines(), 1)
                    if line.startswith("<<<<<<< local")]


def doc_merge(db: Database, manuscript: dict, query: str, service,
              docs_service, out=None,
              bridge: "DocBridge | None" = None) -> dict:
    """Three-way merge of the local file and its tab against the pushed
    base (`git merge-file -p`, labels local/base/doc), written to `out`
    (default `_drafts/<stem>.merged.md` under the manuscript, which
    observation ignores). Never pushes, never writes the manuscript file.
    Returns {relpath, state, out, conflicts: [line number of each
    conflict region's '<<<<<<< local' line]}."""
    bridge = bridge or manuscript_bridge(manuscript)
    view = doc_three_way(db, manuscript, query, service, docs_service,
                         bridge=bridge)
    relpath = view["relpath"]
    if view["base"] is None:
        raise LookupError(
            f"no pushed base for {relpath}: no saved version hashes to its "
            f"pushed_hash ({view['base_hash'] or 'none recorded'}), so there "
            f"is nothing to merge against. Compare the sides and settle by "
            f"hand: authorlm doc diff {relpath}")
    merged, conflicts = merge3(view["local"], view["base"], view["doc"],
                               relpath)
    # The three sides are embed-free (the Doc never holds image lines);
    # put the file's own picks back under their tags, as a pull does.
    # Without this the draft dropped every ![](_illustrations/…) line,
    # and copying it over the file lost them (2026-10-30).
    _, path = _resolve(bridge, relpath)
    if path.exists():
        merged = reembed(merged, bridge.root,
                         capture_embeds(path.read_text(encoding="utf-8")))
    target = (Path(out) if out else
              bridge.root / "_drafts" / f"{Path(relpath).stem}.merged.md")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(merged, encoding="utf-8")
    return {"relpath": relpath, "state": view["state"], "out": str(target),
            "conflicts": conflicts}


def tab_marked_markdown(db: Database, manuscript: dict, file: str,
                          service, docs_service,
                          bridge: DocBridge | None = None) -> dict:
    """Fetch `file`'s pending-review text straight from the master Doc —
    the authoritative marked text for BOTH doc-transport settles
    (`critique resolve` and a doc-mode `filter resolve`), the
    same way pull_doc does: whole-Doc markdown export + order-aware
    split_tabbed_export (never the textRun walk that critique_tab_text
    used, which discards headings/bold/lists/link targets — it-x7-1).

    Three-ways the form-collapsed (OLD-only) rendering against local, on
    the same base hash push/pull use, so:
      - an edit the author made elsewhere in the tab (outside any pending
        form) still lands, because `state` only reflects that collapsed
        comparison — the returned `marked` text carries the elsewhere
        edit through untouched, same as pull would;
      - a genuine two-sided edit (local AND the Doc's settled content both
        moved off the last agreed base) comes back as state='conflict'
        instead of a side being picked silently.

    Returns {"marked": str | None, "state": "unchanged"|"changed"
    |"local_ahead"|"conflict"|"missing", "dangling": [...],
    "marker_warnings": [...], "collapsed": str}. `collapsed` is the
    form-collapsed text the state was classified on — the base a resolve
    merges a `local_ahead` file's own edits against."""
    bridge = bridge or manuscript_bridge(manuscript)
    meta = _mapping(db, manuscript)
    links = meta.get(bridge.meta_key, {})
    master_id = links.get("_master_id")
    entry = links.get(file) or {}
    tab_id = entry.get("tab_id")
    if not (master_id and tab_id):
        raise LookupError(f"'{file}' has no tab in the master Doc")

    tab_props: list[tuple[str, str]] = []
    tab_doc = None
    if docs_service is not None:
        try:
            tab_doc = master_doc(docs_service, master_id)
            walk_tabs(tab_doc.get("tabs", []), tab_props, [])
        except Exception:  # best-effort ordering — see split_tabbed_export
            pass

    data = master_export(service, docs_service, master_id, db)
    whole = unescape_export_math(
        data.decode("utf-8") if isinstance(data, bytes) else str(data))
    mapped = mapped_files(links, bridge.root)
    pmapped = prompt_links(links) if bridge.meta_key == "gdocs" else {}
    boundaries = (set(mapped) | {MANIFEST_TITLE} | {ILLUS_TAB_TITLE}
                  | set(pmapped) | {t for _, t in tab_props if t})
    # order-aware: a prose heading elsewhere that repeats another tab's
    # title must never be mistaken for that tab's boundary (it-x7-2).
    tab_order = [t for _, t in tab_props if t]
    sections = split_tabbed_export(whole, boundaries, order=tab_order,
                                   anchors=tab_anchors(tab_doc))
    if file not in sections:
        return {"marked": None, "state": "missing", "dangling": [],
                "marker_warnings": []}
    _, dangling = strip_dangling(sections[file])
    marked = normalize_markdown(sections[file])
    # Collapse pending forms to their OLD half purely to classify sync
    # state — `marked` (forms intact) is what actually gets resolved.
    collapsed, marker_warns = form_grammar.strip_pending(marked)
    path = bridge.root / file
    current_raw = path.read_text(encoding="utf-8") if path.exists() else ""
    current = strip_embed_lines(current_raw)
    state = three_way(collapsed, current, entry.get("pushed_hash"))
    return {"marked": marked, "state": state, "dangling": dangling,
            "marker_warnings": marker_warns, "collapsed": collapsed}


def read_manuscript(db: Database, manuscript: dict, service,
                    docs_service=None,
                    bridge: DocBridge | None = None) -> dict:
    """The whole manuscript AS IT STANDS IN THE DOC, every tab at once,
    writing nothing: no local file, no hash, no mapping, no thread or
    comment row changes, and no comment is replied to or resolved. The
    read an outside caller plans new revisions from
    (docs/outside-caller-design.md §3) — `tab_marked_markdown` reads one
    tab and `pull_doc` reads them all but lands them locally and strips
    the forms; this is the all-tabs read that does neither.

    One export of the master Doc, split with `split_tabbed_export` on
    the same boundary set and tab order `pull_doc` uses, plus one
    `fetch_open_comments`. Per file:

      marked    the tab's markdown with every pending form intact, or
                None when the file has no tab in the export
      settled   the same text with the forms collapsed to their OLD
                half — what a pull would land
      state     `three_way` of `settled` against the local file on the
                recorded base: unchanged | changed | local_ahead |
                conflict, or `missing` (no tab yet, or the tab is gone
                from the export)
      forms     the open forms in document order, {kind, old, new};
                kind is replace or insert, old is '' for an insertion
      comments  the open margin comments whose quoted text sits in this
                tab, oldest first
      pushed    whether a base is on record for the tab (a push or a
                pull has agreed its text). `ensure_master` gives every
                file a tab the first time ANY file is pushed, so a file
                never pushed itself has an EMPTY tab and no base: its
                `settled` is empty and its state reads `changed`. That
                tab is not the file's text; `pushed` is how to tell.

    A comment is attributed by its quote, matched against the TAB text
    (the settled text, then the marked text, so a comment anchored on a
    green half still finds its tab). A quote found in no tab or in
    several is never guessed at: it lands in `unattributed_comments`.

    Returns {"doc_id", "url", "files": {relpath: {...}},
    "unattributed_comments": [...], "comments_error": str | None}. A
    manuscript with no master Doc yet makes no Google call and reports
    every local file as `missing`."""
    bridge = bridge or manuscript_bridge(manuscript)
    links = _mapping(db, manuscript).get(bridge.meta_key, {})
    master_id = links.get("_master_id")
    mapped = mapped_files(links, bridge.root)
    from .structure import TOC_FILENAME

    local = sorted(n for n in iter_manuscript_paths(bridge.root)
                   if n != TOC_FILENAME)
    report: dict = {"doc_id": master_id,
                    "url": tab_url(master_id) if master_id else None,
                    "files": {}, "unattributed_comments": [],
                    "comments_error": None}

    def blank(relpath: str) -> dict:
        link = links.get(relpath)
        tab_id = link.get("tab_id") if isinstance(link, dict) else None
        return {"marked": None, "settled": None, "state": "missing",
                "forms": [], "comments": [], "tab_id": tab_id,
                "pushed": bool(isinstance(link, dict)
                               and link.get("pushed_hash")),
                "url": tab_url(master_id, tab_id) if (master_id and tab_id)
                else None,
                "dangling": [], "marker_warnings": []}

    names = list(dict.fromkeys(mapped + local))
    if not master_id:
        report["files"] = {name: blank(name) for name in names}
        return report

    tab_props: list[tuple[str, str]] = []
    tab_doc = None
    if docs_service is not None:
        try:
            tab_doc = master_doc(docs_service, master_id)
            walk_tabs(tab_doc.get("tabs", []), tab_props, [])
        except Exception:  # best-effort ordering — see split_tabbed_export
            pass
    data = master_export(service, docs_service, master_id, db)
    whole = unescape_export_math(
        data.decode("utf-8") if isinstance(data, bytes) else str(data))
    pmapped = prompt_links(links) if bridge.meta_key == "gdocs" else {}
    boundaries = (set(mapped) | {MANIFEST_TITLE} | {ILLUS_TAB_TITLE}
                  | set(pmapped) | {t for _, t in tab_props if t})
    tab_order = [t for _, t in tab_props if t]
    sections = split_tabbed_export(whole, boundaries, order=tab_order,
                                   anchors=tab_anchors(tab_doc))

    for name in names:
        entry = blank(name)
        report["files"][name] = entry
        if name not in mapped or name not in sections:
            continue
        _, entry["dangling"] = strip_dangling(sections[name])
        marked = normalize_markdown(sections[name])
        settled, entry["marker_warnings"] = form_grammar.strip_pending(marked)
        path = bridge.root / name
        current = strip_embed_lines(
            path.read_text(encoding="utf-8") if path.exists() else "")
        entry.update(
            marked=marked, settled=settled,
            state=three_way(settled, current,
                            links[name].get("pushed_hash")),
            forms=[{"kind": f["kind"], "old": f["old"], "new": f["new"]}
                   for f in form_grammar.pending_forms(marked)])

    try:
        open_comments = fetch_open_comments(service, master_id)
    except Exception as err:  # the tabs are still worth returning
        report["comments_error"] = str(err)
        return report
    settled_of = {n: e["settled"] for n, e in report["files"].items()
                  if e["settled"] is not None}
    marked_of = {n: e["marked"] for n, e in report["files"].items()
                 if e["marked"] is not None}
    for c in open_comments:
        quoted = (c.get("quotedFileContent") or {}).get("value") or ""
        relpath, heading = locate_quote(settled_of, quoted)
        if relpath is None:
            relpath, heading = locate_quote(marked_of, quoted)
        row = {"comment_id": c["id"], "quote": quoted,
               "content": c.get("content", ""),
               "author": (c.get("author") or {}).get("displayName"),
               "created": c.get("createdTime"), "heading": heading,
               "replies": [r.get("content", "")
                           for r in c.get("replies", [])]}
        if relpath is None:
            report["unattributed_comments"].append(row)
        else:
            report["files"][relpath]["comments"].append(row)
    return report


def pull_doc(db: Database, manuscript: dict, query: str | None = None,
             service=None, force: bool = False,
             with_comments: bool = True, docs_service=None,
             bridge: DocBridge | None = None) -> dict:
    """Tabbed pull: export the master Doc once, split it into per-tab
    sections, normalize, and write the queried file — or every mapped file
    when query is None. Clears checkouts. Caller collects afterwards.

    By default also harvests every open comment on the master Doc
    (regardless of which file was pulled — comments are author feedback),
    ingests new ones into doc_comments, and leaves them open in the Doc as
    margin threads (never auto-resolved). The report's `comments` list is
    the to-address queue.

    Per-file conflict guard: if a file changed locally since the push AND
    its tab differs from it, both sides were edited — skipped unless
    `force` (the Doc wins; local edits stay in version history)."""
    import hashlib

    bridge = bridge or manuscript_bridge(manuscript)
    meta = _mapping(db, manuscript)
    links = meta.get(bridge.meta_key, {})
    master_id = links.get("_master_id")
    if not master_id:
        raise LookupError("no master Google Doc yet — 'doc push' first")
    report: dict = {"changed": [], "unchanged": [], "conflicts": [],
                    "local_ahead": [], "missing": [], "doc_id": master_id}

    # Drop a stale mapping for the retired Reader-load tab (`manifest.md`
    # before 2026-10-19). If left linked, a full pull treats it as an
    # essay: content can land on disk and a doc_moved toc sync writes it
    # into toc.toml. Local-ghost cleanup on push is separate (#252).
    if OLD_READER_LOAD_TITLE in links:
        links.pop(OLD_READER_LOAD_TITLE, None)

    # Tab reconciliation (best-effort — a pull must survive without it):
    # the Docs API is the authority on what tabs exist. Unknown *.md tabs
    # the author created by hand are adopted (new essays materialize on
    # this very pull) or re-adopted (relinked to an existing file; content
    # drift then surfaces as a conflict, never a silent overwrite).
    tab_props: list[tuple[str, str]] = []
    doc_pairs: list = []
    readopted_files: set[str] = set()
    illus_children: list[tuple[str, str]] = []
    illus_ids: set[str] = set()
    tab_doc = None
    if docs_service is not None:
        try:
            # A file renamed since the last push: its tab takes the new
            # name first, so the sections below are found by title.
            _retitle_tabs(docs_service, master_id, links)
            tab_doc = master_doc(docs_service, master_id)
            walk_tabs(tab_doc.get("tabs", []), tab_props, doc_pairs)
            if bridge.meta_key == "gdocs":
                _, illus_children, illus_ids = illus_subtree(
                    tab_doc.get("tabs", []), links)
            # Container integrity: the root tab named for the manuscript is
            # the Doc's identity and is protected — detect renames (the API
            # cannot fix a root tab; the author must rename it back), and
            # list content tabs still sitting at true root awaiting their
            # one-time drag into the container.
            container_id = links.get("_container_tab")
            if container_id:
                actual = next((t for tid, t in tab_props
                               if tid == container_id), None)
                if actual is not None and actual != bridge.doc_name:
                    report["container_renamed"] = (bridge.doc_name, actual)
                root_titles = [t.get("tabProperties", {}).get("title", "")
                               for t in tab_doc.get("tabs", [])]
                pending = [t for t in root_titles if t.endswith(".md")]
                if pending:
                    report["container_pending"] = pending
        except Exception as err:
            report["tabs_error"] = str(err)
    if tab_props:
        local_files = set(iter_manuscript_paths(bridge.root))
        # The reserved illustrations subtree is invisible to essay
        # classification: its child tabs are titled '<slug>.md' and would
        # otherwise be adopted as new essays.
        cls = classify_tabs([(tid, t) for tid, t in tab_props
                             if tid not in illus_ids], links, local_files)
        ignored = [t for t in cls["ignored"] if t != MANIFEST_TITLE]
        if ignored:
            report["ignored_tabs"] = ignored
        for title, tid in cls["adopted"]:
            links[title] = {"tab_id": tid, "checked_out": False}
            report.setdefault("adopted", []).append(title)
        for title, tid in cls["readopted"]:
            entry = links.get(title) if isinstance(links.get(title), dict) else {}
            entry["tab_id"] = tid
            entry.pop("pushed_hash", None)  # no base survives a relink
            entry["checked_out"] = False
            links[title] = entry
            readopted_files.add(title)
            report.setdefault("readopted", []).append(title)
        if cls["renamed"]:
            report["renamed"] = cls["renamed"]
        if cls["ambiguous"]:
            report["ambiguous_tabs"] = cls["ambiguous"]
        # Prune links whose tab is gone from the Doc AND whose file is
        # retired or gone: nothing is left for the link to name. A live
        # file whose tab vanished keeps its link (the author may have
        # deleted the tab by mistake; push recreates it) and its warning.
        live_ids = {tid for tid, _ in tab_props}
        for f in [f for f, e in links.items()
                  if not f.startswith("_") and isinstance(e, dict)
                  and e.get("tab_id") and e["tab_id"] not in live_ids
                  and not (bridge.root / f).exists()]:
            del links[f]  # drop_link's work, on the meta this pull saves
            report.setdefault("pruned", []).append(f)

    # The revision read before the export: a file this pull leaves
    # holding its tab's text records it as `doc_rev`, so the audiobook
    # page's check after an edit (doc_side_state) can skip reading the
    # tab while the Doc stands there.
    pull_rev = (doc_revision(docs_service, master_id)
                if docs_service is not None else None)
    data = master_export(service, docs_service, master_id, db)
    whole = unescape_export_math(
        data.decode("utf-8") if isinstance(data, bytes) else str(data))
    mapped = mapped_files(links, bridge.root)
    # Every tab title is a split boundary — a tab that isn't a boundary
    # would have its lines swallowed into whichever tab precedes it in the
    # export (the manifest always is one, even without the tab listing).
    # Mapped prompt-tab titles join unconditionally so a docs_service-less
    # pull still separates them.
    pmapped = (prompt_links(links) if bridge.meta_key == "gdocs" else {})
    boundaries = (set(mapped) | {MANIFEST_TITLE} | {ILLUS_TAB_TITLE}
                  | set(pmapped) | {t for _, t in tab_props if t})
    # tab_props is the Docs API's live tab order — pass it through so a
    # prose heading that repeats another tab's title, out of turn, is
    # never mistaken for that tab's boundary (it-x7-2).
    tab_order = [t for _, t in tab_props if t]
    sections = split_tabbed_export(whole, boundaries, order=tab_order,
                                   anchors=tab_anchors(tab_doc))
    targets = mapped
    prompt_targets = sorted(pmapped)
    if query:
        try:
            relpath, _ = _resolve(bridge, query)
        except LookupError:
            # Not a manuscript file — an illustration prompt, perhaps.
            pname = _match_prompt(set(pmapped), query)
            if pname is None:
                raise
            targets, prompt_targets = [], [pname]
        else:
            if relpath not in mapped:
                raise LookupError(f"'{relpath}' has no tab in the master Doc "
                                  "— 'doc push' first")
            targets, prompt_targets = [relpath], []
    for relpath in targets:
        if relpath not in sections:
            report["missing"].append(relpath)
            continue
        # Warn on Doc-pasted images before normalize strips their refs:
        # the Doc's markdown bridge cannot carry images, so they'd vanish.
        _, dangling = strip_dangling(sections[relpath])
        if dangling:
            report.setdefault("dangling_images", {})[relpath] = dangling
        text = normalize_markdown(sections[relpath])
        tab_text = text
        # Margin threads: pending spans (<<old>>{{new}}) are review
        # state living only in the Doc; canonical local text is the old
        # half until the author approves (docs/margin-threads-design.md).
        text, marker_warns = form_grammar.strip_pending(text)
        # A `}}` the author left when hand-resolving one of this file's
        # own forms is not prose (it-459f2c04ef77); any other `}}` is.
        text, remnant = form_grammar.strip_form_remnants(
            text, form_news(db, manuscript["id"], relpath))
        if remnant:
            marker_warns = marker_warns + [
                f"a stray '}}}}' after «{clamp(n)}» (a hand-resolved "
                f"form's leftover) was left out of the local file; "
                f"delete it in the Doc" for n in remnant]
        if marker_warns:
            report.setdefault("marker_warnings", {})[relpath] = marker_warns
        # A form in the tab that lost a marker (`<<old>>{{new` or a
        # paragraph `{{new` with no closing `}}`) collapses to nothing a reader can trust: writing it
        # put the markers into the manuscript. The file is left as it is
        # and named, until the form is mended or removed in the Doc
        # (2026-10-30, discernment.md).
        if form_grammar.has_broken_forms(text):
            report.setdefault("unterminated", []).append(relpath)
            continue
        path = bridge.root / relpath
        current_raw = path.read_text(encoding="utf-8") if path.exists() else ""
        # A marked local file is MID-SETTLE: its bytes carry staged
        # <<old>>{{new}} proposals the author may have post-edited, and
        # overwriting them with the tab would discard the resolve without
        # saying so. The checkout gate makes this mostly unreachable (a
        # marked file is not checked out, so nothing pulls it) — but
        # "mostly unreachable" is not a guard, and --force must not be
        # able to reach past it either. Skipped and reported by name,
        # the shape `conflicts` and `local_ahead` already use; the
        # remedy is `filter resolve` or `filter unmark`
        # (filter-pass design §2.3).
        if form_grammar.has_replacement(current_raw):
            report.setdefault("marked", []).append(relpath)
            entry = links[relpath]
            entry["checked_out"] = False
            continue
        # The sidecar guard (§15.22 §2.6) — the highest-value line in
        # this feature. One bad Docs export (a table converted to
        # bullets, a table dropped) would otherwise destroy the whole
        # pronunciation dictionary on the next pull, silently, with the
        # only recovery in a version history nobody thinks to look at.
        # A pull that parses to FEWER rows is NOT guarded: that is an
        # author deleting a row in the Doc, which is legitimate and must
        # work. Zero rows against a local file that has rows is not an
        # edit, it is a loss — and `--force` must not reach past it, for
        # the same reason the marked-file guard above refuses it:
        # "mostly unreachable" is not a guard, and neither is a guard
        # with a flag that turns it off.
        if _sidecar_would_be_emptied(relpath, text, current_raw):
            report.setdefault("sidecar_unparsable", []).append(relpath)
            continue
        # The same guard for a comic strip, and for the same reason: a
        # strip whose panels came back run together is a loss, and
        # `--force` does not reach past it.
        if strip_would_be_lost(text, current_raw):
            report.setdefault("strip_unparsable", []).append(relpath)
            continue
        # The bridge's canonical text is embed-free: illustration embed
        # lines are local derived machinery, so every comparison strips
        # them and a pull re-inserts them (the prior pick wins).
        current = strip_embed_lines(current_raw)
        entry = links[relpath]
        state = three_way(text, current, entry.get("pushed_hash"))
        if relpath in readopted_files and state == "changed" and current:
            # A relink has no trustworthy base: when both sides hold
            # content and differ, choosing is the author's call — never
            # the Doc-wins default.
            state = "conflict"
        if state == "conflict" and not force:
            report["conflicts"].append(relpath)
            continue
        if state == "local_ahead" and not force:
            # The Doc was never edited after the push; only local moved.
            # Keeping local is safe — the tab is stale, not rival. The base
            # stays valid (it still equals the tab), so no hash update.
            report["local_ahead"].append(relpath)
            entry["checked_out"] = False
            continue
        if state in ("conflict", "local_ahead"):
            report.setdefault("forced", []).append(relpath)
        if text != current:
            path.write_text(reembed(text, bridge.root,
                                    capture_embeds(current_raw)),
                            encoding="utf-8")
            report["changed"].append(relpath)
        elif not path.exists():
            # An adopted tab with no content still materializes: the file
            # must exist for toc placement and future pushes.
            path.write_text(reembed(text, bridge.root), encoding="utf-8")
            report["changed"].append(relpath)
        else:
            report["unchanged"].append(relpath)
        entry["checked_out"] = False
        # The pulled content is the new agreed base for three-way compare.
        entry["pushed_hash"] = hashlib.sha256(text.encode()).hexdigest()[:16]
        if pull_rev and tab_text == text:
            _keep_pushed(db, manuscript, text)
            entry["doc_rev"] = pull_rev
        else:
            entry.pop("doc_rev", None)

    # Illustration prompt tabs: same three-way discipline, reported under
    # their display path so conflicts and changes read like file paths.
    # Doc-side deletions never delete locally (the file is canonical; the
    # next push recreates the tab), so a missing section only reports.
    if prompt_targets:
        # Pre-write recovery point (X7-3): _illustrations/prompts/*.md
        # holds canonical author text nothing else snapshots — collect()
        # skips '_'-prefixed dirs on purpose. Must run before the loop
        # below writes anything.
        snapshot_prompts(db, manuscript, source="pre-doc-pull")
        title_of = dict(illus_children)
        prompts_dir = bridge.root / ILLUS_DIR / PROMPTS_SUBDIR
        if illus_children:
            known = {e.get("tab_id") for e in pmapped.values()}
            unknown = [t for tid, t in illus_children if tid not in known]
            if unknown:
                report["prompt_unknown"] = unknown
        for name in prompt_targets:
            entry = pmapped[name]
            display = ILLUS_DISPLAY_PREFIX + name
            actual = title_of.get(entry.get("tab_id"))
            if actual is not None and actual != name:
                report.setdefault("prompt_renamed", []).append((name, actual))
                continue
            if name not in sections:
                report["missing"].append(display)
                continue
            text = normalize_markdown(sections[name])
            path = prompts_dir / name
            raw = (path.read_text(encoding="utf-8")
                   if path.exists() else "")
            # Preview embeds are local derived machinery: compared
            # embed-free, preserved across the pull's rewrite.
            current, prior_embeds = split_prompt_embeds(raw)
            state = three_way(text, current, entry.get("pushed_hash"))
            if state == "conflict" and not force:
                report["conflicts"].append(display)
                continue
            if state == "local_ahead" and not force:
                report["local_ahead"].append(display)
                continue
            if state in ("conflict", "local_ahead"):
                report.setdefault("forced", []).append(display)
            if text != current:
                prompts_dir.mkdir(parents=True, exist_ok=True)
                path.write_text(join_prompt_embeds(text, prior_embeds),
                                encoding="utf-8")
                report["changed"].append(display)
            else:
                report["unchanged"].append(display)
            entry["pushed_hash"] = hashlib.sha256(
                text.encode()).hexdigest()[:16]

    # TOC ↔ tab-structure sync (pull direction): the Doc's tab order and
    # nesting are the author's reordering interface. Three-way, like file
    # content: only-Doc-moved rewrites toc.toml; only-local-moved defers to
    # the next push; both → conflict, touch nothing.
    if doc_pairs and query is None and bridge.toc_sync:
        from .structure import (TOC_FILENAME, is_outside, is_sidecar,
                                parse_toc_tree, toc_outside,
                                tree_to_parents)

        linked = {f for f, e in links.items()
                  if not f.startswith("_") and isinstance(e, dict)
                  and e.get("tab_id")}
        # SIDECAR GUARD 2 of 3 (§15.22 §2.5 row 24). Same mismatched
        # comparison as sync_tab_structure's, on the pull side: the
        # dictionary has a tab and can never be in toc.toml, so leaving
        # it in `doc_struct` would report a permanent conflict — and,
        # worse, a `doc_moved` verdict would hand it to
        # rewrite_toc_from_doc.
        toc_path = bridge.root / TOC_FILENAME
        # Tabs declared outside the book (papers, side pieces) are
        # mirrored but have no place in the reading order.
        outside = (toc_outside(toc_path.read_text(encoding="utf-8"))
                   if toc_path.exists() else [])
        doc_struct = [(n, p if p in linked else None)
                      for n, p in doc_pairs
                      if n in linked and not is_sidecar(n)
                      and n != OLD_READER_LOAD_TITLE
                      and not is_outside(n, outside)]
        local_tree = (parse_toc_tree(toc_path.read_text(encoding="utf-8"))
                      if toc_path.exists() else [])
        tabbed = {n for n, _ in doc_struct}
        local_struct = [(n, p if p in tabbed else None)
                        for n, p in tree_to_parents(local_tree)
                        if n in tabbed]
        base = ([tuple(x) for x in links["_tab_structure"]]
                if links.get("_tab_structure") else None)
        toc_state = classify_structure(doc_struct, local_struct, base)
        if toc_state == "doc_moved":
            rewrite_toc_from_doc(manuscript, doc_struct, local_tree)
            links["_tab_structure"] = [list(x) for x in doc_struct]
            report["toc_updated"] = True
        elif toc_state == "insync":
            links["_tab_structure"] = [list(x) for x in doc_struct]
        elif toc_state == "local_moved":
            report["toc_ahead"] = True
        else:
            report["toc_conflict"] = toc_state
            doc_set = {tuple(x) for x in doc_struct}
            local_set = {tuple(x) for x in local_struct}
            report["toc_conflict_pairs"] = {
                "doc": [tuple(x) for x in doc_struct
                        if tuple(x) not in local_set],
                "toc": [tuple(x) for x in local_struct
                        if tuple(x) not in doc_set]}
    _save_mapping(db, manuscript, meta)

    if with_comments:
        harvest_comments(db, manuscript, master_id, service, docs_service,
                         bridge, report)
    report["threads"] = threads_mod.ledger(db, manuscript["id"])
    return report


def harvest_comments(db: Database, manuscript: dict, master_id: str,
                     service, docs_service, bridge: DocBridge,
                     report: dict) -> None:
    """Fetch every open Doc comment, ingest the fresh ones, reconcile
    stale rows against ones the author resolved by hand in the Doc, and
    run the verdict machine — the comment half of a pull, shared with
    session-start reconcile (it-d469ecbf3999: the margin is a working
    conversation; a session must not open blind to it). Failures land in
    report['comments_error'], never raise."""
    from .revisions import read_manuscript_files

    try:
        open_comments = fetch_open_comments(service, master_id)
    except Exception as err:  # harvest failure must never break a pull
        report["comments_error"] = str(err)
        return

    # Reconcile first, on every harvest — including an empty open set,
    # which is exactly the case an author resolving everything by hand
    # produces (it-ce3f6078b674: a comment resolved in the Doc UI, not
    # through 'doc decide' or a written-thread receipt, otherwise stays
    # 'ingested' forever). No reply is posted here — the author already
    # closed it in the Doc; only the local record needs to catch up.
    open_ids = {c["id"] for c in open_comments}
    stale = db.all(
        "SELECT id, comment_id FROM doc_comments WHERE manuscript_id = ? "
        "AND state = 'ingested'", (manuscript["id"],))
    reconciled = [row["comment_id"] for row in stale
                 if row["comment_id"] not in open_ids]
    for row in stale:
        if row["comment_id"] not in open_ids:
            db.update("doc_comments", row["id"], {"state": "resolved"})
    if reconciled:
        report["comments_reconciled"] = reconciled

    if open_comments:
        files = {bridge.display_prefix + rel: text
                 for rel, text in
                 read_manuscript_files(bridge.root).items()}
        # Margin threads: comments are conversations now — never
        # auto-resolved. New comments are ingested and surfaced to
        # chat for proposal drafting; replies on threads we own are
        # the verdict machine's input (step 2).
        # Fresh, or ingested earlier without a file: the second kind is
        # offered again so a later pull can place it (ingest_comments
        # updates the row, never duplicates it).
        fresh = [c for c in open_comments
                 if threads_mod.get_thread(
                     db, manuscript["id"], c["id"]) is None
                 and db.one(
                     "SELECT id FROM doc_comments WHERE "
                     "manuscript_id = ? AND comment_id = ? "
                     "AND file IS NOT NULL AND file != ''",
                     (manuscript["id"], c["id"])) is None]
        report["comments"] = ingest_comments(
            db, manuscript, fresh, files)
        # Every open comment a pull has already shown, listed again on
        # each pull until it is settled (2026-10-26: comments listed once
        # dropped out of view, and four were orphaned unnoticed). One whose
        # quote is in no file has lost its anchor text: say so.
        report["still_open"] = still_open_comments(
            db, manuscript, open_comments, fresh, files)
        report["thread_replies"] = []
        for c in open_comments:
            thread = threads_mod.get_thread(
                db, manuscript["id"], c["id"])
            if thread is None:
                continue
            for reply in c.get("replies", []):
                content = reply.get("content", "")
                if content and not threads_mod.is_ours(content):
                    report["thread_replies"].append({
                        "comment_id": c["id"],
                        "state": thread["state"],
                        "reply": content,
                        "verdict": threads_mod.classify_reply(content),
                    })
    # The verdict machine runs even when nothing is open: a fully
    # resolved margin is exactly when withdraw sweeps must fire.
    report["thread_actions"] = advance_threads(
        db, manuscript, open_comments, service, docs_service,
        bridge)


def reconcile(db: Database, manuscript: dict, service,
              docs_service=None) -> dict:
    """Session-start reconciliation over the master Doc's tabs, using the
    three-way state (agreed base / local / tab):

    - tab == local            → in sync (checkout cleared)
    - only the tab changed    → auto-pull (safe: local matches the base)
    - only local changed      → auto-push (safe: tab matches the base);
                                needs the Docs service — reported as
                                pending_push when it's unavailable
    - both changed            → CONFLICT — touch nothing, report loudly
    - no base recorded + drift → treated as a conflict (can't judge safety)

    Per-file errors are collected, never raised — reconciliation must not
    block a writing session."""
    import hashlib as _hashlib

    report: dict = {"in_sync": [], "pulled": [], "pushed": [],
                    "pending_push": [], "conflicts": [], "errors": []}
    meta = _mapping(db, manuscript)
    links = meta.get("gdocs", {})
    master_id = links.get("_master_id")
    if not master_id:
        return report
    try:
        data = master_export(service, docs_service, master_id, db)
    except Exception as err:  # network, API — never block the session
        report["errors"].append({"file": "(master doc)", "error": str(err)})
        return report
    whole = unescape_export_math(
        data.decode("utf-8") if isinstance(data, bytes) else str(data))
    mapped = mapped_files(links, Path(manuscript["path"]))
    pmapped = prompt_links(links)
    # Every tab title is a split boundary, mapped or not — the same rule
    # pull_doc follows. A hand-made tab that is NOT a boundary has its
    # heading and body swallowed into whichever tab precedes it in the
    # export, and the three-way check then reads that as a Doc-side edit
    # and writes it over the local file (it-307dc1279a7e).
    tab_props: list[tuple[str, str]] = []
    tab_doc = None
    if docs_service is not None:
        try:
            tab_doc = master_doc(docs_service, master_id)
            walk_tabs(tab_doc.get("tabs", []), tab_props, [])
        except Exception as err:  # never block a writing session
            report["errors"].append({"file": "(tab listing)",
                                     "error": str(err)})
    known = set(mapped) | {MANIFEST_TITLE} | {ILLUS_TAB_TITLE} | set(pmapped)
    titles = {t for _, t in tab_props if t}
    # tab_props is the Docs API's live tab order — pass it through so a
    # prose heading that repeats another tab's title, out of turn, is
    # never mistaken for that tab's boundary (it-x7-2).
    tab_order = [t for _, t in tab_props if t]
    sections = split_tabbed_export(whole, known | titles, order=tab_order,
                                   anchors=tab_anchors(tab_doc))
    ignored = sorted(t for t in titles - known
                     if t != manuscript["name"])
    if ignored:
        report["ignored_tabs"] = ignored
    dirty = False
    for relpath in mapped:
        entry = links[relpath]
        try:
            # Missing from the export ≠ empty tab. `sections.get(..., "")`
            # treated a deleted/renamed tab as Doc-cleared content, so a
            # local file still matching pushed_hash was auto-pulled to
            # empty — session-start data loss (pull_doc already guards
            # with membership; prompts below do too).
            if relpath not in sections:
                title = dict(tab_props).get(entry.get("tab_id"))
                if title is not None and title != relpath:
                    report["errors"].append({
                        "file": relpath,
                        "error": f"its tab is now titled '{title}' — "
                                 "'doc pull' renames the file to match"})
                    continue
                report["errors"].append({
                    "file": relpath,
                    "error": "tab missing from the Doc export — local "
                             "file left untouched; the next 'doc push' "
                             "recreates the tab"})
                continue
            doc_text = normalize_markdown(sections[relpath])
            # Pending margin-thread spans are review state, not content:
            # canonical comparison uses the old half on the Doc side too.
            doc_text, _ = form_grammar.strip_pending(doc_text)
            # Same remnant + broken-form gate as pull_doc: a `}}` left
            # from a hand-resolved form of this file is not prose, and a
            # form that lost a marker must not auto-pull into the local
            # file (2026-11-02: session-start reconcile wrote
            # `{{unterminated…` into the manuscript after #331 taught
            # pull_doc to refuse the same tab).
            doc_text, _ = form_grammar.strip_form_remnants(
                doc_text, form_news(db, manuscript["id"], relpath))
            if form_grammar.has_broken_forms(doc_text):
                report["errors"].append({
                    "file": relpath,
                    "error": "tab has a form that lost a marker "
                             "(<<, >>, {{ or }}); local file left "
                             "untouched — mend or remove it in the Doc, "
                             "then pull"})
                continue
            path = Path(manuscript["path"]) / relpath
            local_raw = (path.read_text(encoding="utf-8")
                         if path.exists() else "")
            # Embed-free comparison, like push/pull: local embed lines
            # are derived machinery the Doc never carries.
            local_text = strip_embed_lines(normalize_markdown(local_raw))
            base = entry.get("pushed_hash")
            local_hash = _hashlib.sha256(local_text.encode()).hexdigest()[:16]
            doc_hash = _hashlib.sha256(doc_text.encode()).hexdigest()[:16]
            if doc_text == local_text:
                if entry.get("checked_out"):
                    entry["checked_out"] = False
                    dirty = True
                if entry.get("pushed_hash") != local_hash:
                    entry["pushed_hash"] = local_hash
                    dirty = True
                report["in_sync"].append(relpath)
            elif base and local_hash == base and strip_would_be_lost(
                    doc_text, local_raw):
                report.setdefault("strip_unparsable", []).append(relpath)
            elif base and local_hash == base:
                path.write_text(reembed(doc_text, Path(manuscript["path"]),
                                        capture_embeds(local_raw)),
                                encoding="utf-8")
                entry.update(checked_out=False, pushed_hash=doc_hash)
                dirty = True
                report["pulled"].append(relpath)
            elif base and doc_hash == base:
                if docs_service is None:
                    report["pending_push"].append(relpath)
                else:
                    if dirty:
                        _save_mapping(db, manuscript, meta)
                        dirty = False
                    pushed = push_doc(db, manuscript, relpath,
                                      service=service,
                                      docs_service=docs_service)
                    if pushed.get("held"):
                        report.setdefault("held", {})[relpath] = (
                            pushed["held"])
                    meta = _mapping(db, manuscript)
                    links = meta.get("gdocs", {})
                    report["pushed"].append(relpath)
            else:
                report["conflicts"].append(relpath)
        except Exception as err:  # network, API — never block the session
            report["errors"].append({"file": relpath, "error": str(err)})

    # Illustration prompt tabs: same three-way discipline. A section
    # missing from the export (tab deleted Doc-side) only reports — the
    # local file is canonical and the next push recreates the tab. A
    # locally deleted file whose tab is unchanged auto-pushes, which
    # prunes the tab.
    prompt_ahead = []
    if pmapped:
        # Pre-write recovery point (X7-3) — same seam as pull_doc above:
        # session-start reconcile can also auto-pull a prompt tab, and
        # nothing else snapshots these files before that write.
        snapshot_prompts(db, manuscript, source="pre-reconcile")
    for name, entry in sorted(pmapped.items()):
        display = ILLUS_DISPLAY_PREFIX + name
        try:
            if name not in sections:
                report["errors"].append({
                    "file": display, "error": "tab missing from the Doc — "
                    "the next 'doc push' recreates it"})
                continue
            doc_text = normalize_markdown(sections[name])
            path = (Path(manuscript["path"]) / ILLUS_DIR / PROMPTS_SUBDIR
                    / name)
            raw = (path.read_text(encoding="utf-8")
                   if path.exists() else "")
            # Embed-free comparison, like push/pull: preview embeds are
            # derived machinery the Doc never carries.
            local_text, prior_embeds = split_prompt_embeds(
                normalize_markdown(raw))
            base = entry.get("pushed_hash")
            local_hash = _hashlib.sha256(
                local_text.encode()).hexdigest()[:16]
            doc_hash = _hashlib.sha256(doc_text.encode()).hexdigest()[:16]
            if doc_text == local_text:
                if entry.get("pushed_hash") != local_hash:
                    entry["pushed_hash"] = local_hash
                    dirty = True
                report["in_sync"].append(display)
            elif base and local_hash == base:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(join_prompt_embeds(doc_text, prior_embeds),
                                encoding="utf-8")
                entry["pushed_hash"] = doc_hash
                dirty = True
                report["pulled"].append(display)
            elif base and doc_hash == base:
                prompt_ahead.append(display)
            else:
                report["conflicts"].append(display)
        except Exception as err:  # network, API — never block the session
            report["errors"].append({"file": display, "error": str(err)})
    if prompt_ahead:
        if docs_service is None:
            report["pending_push"].extend(prompt_ahead)
        else:
            if dirty:
                _save_mapping(db, manuscript, meta)
                dirty = False
            try:
                push_prompt_tabs(db, manuscript, service, docs_service)
                meta = _mapping(db, manuscript)
                links = meta.get("gdocs", {})
                report["pushed"].extend(prompt_ahead)
            except Exception as err:
                report["errors"].append({"file": "(illustration prompts)",
                                         "error": str(err)})

    if dirty:
        _save_mapping(db, manuscript, meta)
    # The margin is a working conversation: a session must not open
    # blind to it (it-d469ecbf3999). Same harvest as a pull; failures
    # land in the report, never block the session.
    harvest_comments(db, manuscript, master_id, service, docs_service,
                     manuscript_bridge(manuscript), report)
    return report


# ------------------------------------------- illustration prompt mirror
# (the reserved 'illustrations' tab tree: one child tab per file in
# _illustrations/prompts/, body = the canonical prompt text, editable in
# the Doc and pulled back with the same three-way machinery as essays.
# Local files stay canonical: Doc-side tab deletions are recoverable —
# the next push recreates the tab — while a locally deleted prompt file
# prunes its tab at the next push.)

ILLUS_TAB_TITLE = "illustrations"
ILLUS_KEY_PREFIX = "_illusprompt/"          # reserved mapping keys
ILLUS_DISPLAY_PREFIX = "_illustrations/prompts/"
ILLUS_SENTINEL = ("Illustration prompt descriptions — one subtab per "
                  "prompt file; the text is the canonical description. "
                  "Edit freely (synced back on pull); do not rename or "
                  "hand-add subtabs.\n")


def prompt_links(links: dict) -> dict[str, dict]:
    """{<slug>.md: entry} for every reserved prompt key in the mapping."""
    return {k[len(ILLUS_KEY_PREFIX):]: e for k, e in links.items()
            if k.startswith(ILLUS_KEY_PREFIX) and isinstance(e, dict)}


def illus_subtree(tabs: list, links: dict) -> tuple[str | None, list, set]:
    """Locate the reserved 'illustrations' tab in a raw tab tree (by the
    remembered id, falling back to its reserved title): (tab_id, direct
    children as [(tab_id, title)], every subtree id including the root).
    The id set is the classification guard — nothing under the reserved
    tab may ever be adopted as an essay."""
    wanted = links.get("_illustrations_tab")

    def find(nodes):
        for node in nodes or []:
            props = node.get("tabProperties", {})
            if (props.get("tabId") == wanted
                    or (wanted is None
                        and props.get("title") == ILLUS_TAB_TITLE)):
                return node
            hit = find(node.get("childTabs"))
            if hit:
                return hit
        return None

    root = find(tabs)
    if root is None:
        return None, [], set()
    children = [(c.get("tabProperties", {}).get("tabId"),
                 c.get("tabProperties", {}).get("title", ""))
                for c in root.get("childTabs") or []]
    ids = set()

    def collect(node):
        ids.add(node.get("tabProperties", {}).get("tabId"))
        for child in node.get("childTabs") or []:
            collect(child)

    collect(root)
    return root.get("tabProperties", {}).get("tabId"), children, ids


def plan_prompt_sync(local: dict[str, str], mapped: dict[str, dict],
                     children: list[tuple[str, str]]) -> dict:
    """Pure diff of local prompt files against the mapping and the Doc's
    actual child tabs: {create, rewrite, prune, unknown, renamed}.
    Changed-only — rewrite fires on a pushed_hash mismatch; a mapped tab
    that vanished Doc-side lands in create (deletions there are
    recoverable); a hand-made tab is unknown and left untouched."""
    import hashlib

    title_of = dict(children)
    known_ids = {e.get("tab_id") for e in mapped.values()}
    plan: dict = {"create": [], "rewrite": [], "prune": [],
                  "unknown": [], "renamed": []}
    for name, text in sorted(local.items()):
        entry = mapped.get(name) or {}
        tab_id = entry.get("tab_id")
        if tab_id in title_of:
            if title_of[tab_id] != name:
                plan["renamed"].append((name, title_of[tab_id]))
            pushed = hashlib.sha256(text.encode()).hexdigest()[:16]
            if entry.get("pushed_hash") != pushed:
                plan["rewrite"].append(name)
        else:
            plan["create"].append(name)
    name_of = {e.get("tab_id"): n for n, e in mapped.items()}
    for tab_id, title in children:
        if tab_id in known_ids:
            if name_of[tab_id] not in local:
                plan["prune"].append((name_of[tab_id], tab_id))
        else:
            plan["unknown"].append(title)
    return plan


def _match_prompt(names, query: str) -> str | None:
    """Resolve a push/pull query against prompt file names: exact name,
    display path, or an unambiguous substring."""
    q = query.strip()
    if q.startswith(ILLUS_DISPLAY_PREFIX):
        q = q[len(ILLUS_DISPLAY_PREFIX):]
    if q in names:
        return q
    hits = [n for n in names if q.lower() in n.lower()]
    return hits[0] if len(hits) == 1 else None


def _write_illus_root(docs_service, master_id: str, tab_id: str) -> None:
    """The reserved tab's own body is a fixed sentinel, rewritten on
    every prompt push so hand edits never accumulate there."""
    requests: list[dict] = []
    end = _tab_end(docs_service, master_id, tab_id)
    if end > 2:
        requests.append({"deleteContentRange": {"range": {
            "tabId": tab_id, "startIndex": 1, "endIndex": end - 1}}})
    requests.append({"insertText": {
        "location": {"tabId": tab_id, "index": 1},
        "text": ILLUS_SENTINEL}})
    _execute(docs_service.documents().batchUpdate(
        documentId=master_id, body={"requests": requests}))


def push_prompt_tabs(db: Database, manuscript: dict, service,
                     docs_service) -> dict:
    """Mirror _illustrations/prompts/ into the reserved tab tree —
    changed-only. Creates the root tab on first need (root-level like the
    manifest, created once and never property-updated — the API 500s on
    all root-tab property changes), creates/rewrites child tabs whose
    pushed_hash moved, prunes tabs whose local file is gone. Never
    touches essay tabs; the manuscript bridge only."""
    import hashlib

    meta = _mapping(db, manuscript)
    links = meta.setdefault("gdocs", {})
    master_id = links.get("_master_id")
    if not master_id:
        return {"skipped": "no master doc"}
    root = Path(manuscript["path"])
    local: dict[str, str] = {}
    directory = root / ILLUS_DIR / PROMPTS_SUBDIR
    for path in (sorted(directory.glob("*.md"))
                 if directory.is_dir() else []):
        raw = path.read_text(encoding="utf-8")
        normalized = normalize_markdown(raw)
        if normalized != raw:
            path.write_text(normalized, encoding="utf-8")
        # Preview embeds are derived machinery — the Doc, the hash, and
        # the three-way base never see them.
        local[path.name] = split_prompt_embeds(normalized)[0]

    doc = master_doc(docs_service, master_id)
    illus_id, children, _ = illus_subtree(doc.get("tabs", []), links)
    report: dict = {"created": [], "updated": [], "pruned": [],
                    "unknown": [], "renamed": []}
    if illus_id is None:
        if not local:
            return report  # no prompts and no tab: nothing to mirror
        reply = _execute(docs_service.documents().batchUpdate(
            documentId=master_id,
            body={"requests": [{"addDocumentTab": {
                "tabProperties": {"title": ILLUS_TAB_TITLE}}}]},
        ))
        illus_id = reply["replies"][0]["addDocumentTab"][
            "tabProperties"]["tabId"]
        children = []
    links["_illustrations_tab"] = illus_id

    plan = plan_prompt_sync(local, prompt_links(links), children)
    report["unknown"] = plan["unknown"]
    report["renamed"] = plan["renamed"]
    for name in plan["create"]:
        reply = _execute(docs_service.documents().batchUpdate(
            documentId=master_id,
            body={"requests": [{"addDocumentTab": {"tabProperties": {
                "title": name, "parentTabId": illus_id}}}]},
        ))
        tab_id = reply["replies"][0]["addDocumentTab"][
            "tabProperties"]["tabId"]
        links[ILLUS_KEY_PREFIX + name] = {"tab_id": tab_id}
        report["created"].append(name)
    for name in plan["create"] + plan["rewrite"]:
        entry = links[ILLUS_KEY_PREFIX + name]
        _rewrite_tab(service, docs_service, master_id, entry["tab_id"],
                     local[name], f"authorlm-temp-prompt-{Path(name).stem}")
        entry["pushed_hash"] = hashlib.sha256(
            local[name].encode()).hexdigest()[:16]
        if name in plan["rewrite"]:
            report["updated"].append(name)
    for name, tab_id in plan["prune"]:
        _execute(docs_service.documents().batchUpdate(
            documentId=master_id,
            body={"requests": [{"deleteTab": {"tabId": tab_id}}]},
        ))
        links.pop(ILLUS_KEY_PREFIX + name, None)
        report["pruned"].append(name)
    try:
        _write_illus_root(docs_service, master_id, illus_id)
    except Exception:
        pass  # the sentinel is cosmetic, never fatal to a push
    _save_mapping(db, manuscript, meta)
    return report


# ------------------------------------------------------- margin threads
# (docs/margin-threads-design.md — the Docs/Drive side; deterministic
# grammar lives in form_grammar.py, records in threads.py)

def _utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _paragraphs_in_body(content: list) -> list[dict]:
    """Structural paragraph elements from a Docs body, descending into
    table cells. Top-level `item.get("paragraph")` alone misses every
    cell; after tables started reaching tabs (transplant_requests),
    `_tab_runs` / `_locate_in_tab` then mapped post-table prose onto
    indices inside the table and planted forms in the wrong place."""
    out: list[dict] = []
    for item in content or []:
        if "paragraph" in item:
            out.append(item)
            continue
        table = item.get("table")
        if not table:
            continue
        for row in table.get("tableRows", []):
            for cell in row.get("tableCells", []):
                out.extend(_paragraphs_in_body(cell.get("content", [])))
    return out


def _tab_runs(docs_service, master_id: str, tab_id: str) -> list[tuple[int, str]]:
    """(doc_start_index, content) for every text run in a tab, in order —
    including runs inside table cells."""
    doc = master_doc(docs_service, master_id)
    runs: list[tuple[int, str]] = []

    def walk(tabs):
        for tab in tabs:
            if tab.get("tabProperties", {}).get("tabId") == tab_id:
                body = tab.get("documentTab", {}).get("body", {}).get(
                    "content", [])
                for item in _paragraphs_in_body(body):
                    for el in item.get("paragraph", {}).get("elements", []):
                        run = el.get("textRun")
                        if run and run.get("content"):
                            runs.append((el.get("startIndex", 0),
                                         run["content"]))
            walk(tab.get("childTabs", []))
    walk(doc.get("tabs", []))
    return runs


def _locate_in_tab(docs_service, master_id: str, tab_id: str,
                   needle: str, occurrence: int = 0,
                   runs: list[tuple[int, str]] | None = None
                   ) -> tuple[int, int] | None:
    """(start, end) doc indices (UTF-16 units) of the
    (`occurrence`+1)-th verbatim occurrence of `needle` in the tab, or
    None when the tab holds fewer than that many. Exactness is law: no
    normalization, no fuzz (design: an approval authorizes one exact
    transformation).

    `occurrence` defaults to 0 — the FIRST match, which is exactly what
    a hand-quoted span means and what `propose_change` still passes.

    A producer writing SEVERAL forms into one tab must compute it.
    Two staged edits whose old halves are byte-identical (two identical
    paragraphs in one essay — a refrain, a liturgical repetition) both
    searched for the same needle and both resolved to the same span; the
    descending write order then landed the second write INSIDE the
    wrapper the first had planted, and `form_grammar.PENDING`, being
    non-greedy, matched `<<<<old>>{{new}}` at resolve and left the rest
    of the wrapper in the author's manuscript as literal text. Text
    corruption, not a cosmetic fault (design-filter-doc-settle §9.3).

    `runs` is the caller's own `_tab_runs` read of the tab as it stands
    now (nothing written since), in place of a second read."""
    if runs is None:
        runs = _tab_runs(docs_service, master_id, tab_id)
    full = "".join(content for _, content in runs)
    offset = -1
    for _ in range(occurrence + 1):
        offset = full.find(needle, offset + 1)
        if offset < 0:
            return None

    def doc_index_at(py_offset: int) -> int:
        """Doc index of the character at `py_offset` in `full`.

        Runs are not always contiguous in Doc index space: a table's
        structural markers sit between the last cell run and the next
        paragraph. Mapping a boundary with `<=` pinned the start of
        post-table prose to the end of the preceding cell (and, before
        `_tab_runs` walked cells, into the table itself)."""
        seen = 0
        for start, content in runs:
            if py_offset < seen + len(content):
                return start + _utf16_len(content[: py_offset - seen])
            seen += len(content)
        raise ValueError("offset beyond tab text")

    def doc_index_end(py_offset: int) -> int:
        """Exclusive end index for a span ending at `py_offset` in `full`."""
        if py_offset <= 0:
            return runs[0][0] if runs else 1
        if py_offset > len(full):
            raise ValueError("offset beyond tab text")
        if py_offset == len(full):
            start, content = runs[-1]
            return start + _utf16_len(content)
        # One past the last character of the span: that character's Doc
        # index plus its UTF-16 width, so a gap after a cell is not
        # swallowed into the range.
        ch = full[py_offset - 1]
        return doc_index_at(py_offset - 1) + _utf16_len(ch)

    return doc_index_at(offset), doc_index_end(offset + len(needle))


def propose_change(db: Database, manuscript: dict, comment_id: str,
                   old: str, new: str, note: str,
                   service=None, docs_service=None,
                   bridge: DocBridge | None = None) -> dict:
    """Register a proposal on an author comment: edit the tab into the
    pending-change form <<old>>{{new}} (anchor survives — boundary
    insertions only), style it like track-changes, post the prefixed
    reply, and record the thread. The prose itself was drafted in chat;
    this is the state machine's write."""
    from .threads import PREFIX, create_thread, get_thread

    bridge = bridge or manuscript_bridge(manuscript)
    mid = manuscript["id"]
    comment = db.one(
        "SELECT * FROM doc_comments WHERE manuscript_id = ? AND comment_id = ?",
        (mid, comment_id),
    )
    if comment is None:
        raise LookupError(f"no ingested comment '{comment_id}' — pull first")
    if get_thread(db, mid, comment_id):
        raise ValueError("this comment already has a thread")
    # Delimiter refusal is in `_mark_replace_requests` (form construction):
    # {{…}} closes at the first `}}`, so nested braces would truncate.
    relpath = (comment["file"] or "").removeprefix(bridge.display_prefix)
    if not relpath:
        raise LookupError("the comment's file could not be attributed — "
                          "propose needs a located anchor")
    meta = _mapping(db, manuscript)
    links = meta.get(bridge.meta_key, {})
    master_id = links.get("_master_id")
    entry = links.get(relpath) or {}
    tab_id = entry.get("tab_id")
    if not (master_id and tab_id):
        raise LookupError(f"'{relpath}' has no tab in the master Doc")

    span = _locate_in_tab(docs_service, master_id, tab_id, old)
    if span is None:
        raise LookupError(
            "the proposal's old text was not found verbatim in the tab — "
            "the passage may have changed; re-draft against current text")
    start, end = span
    requests = _mark_replace_requests(tab_id, start, end, old, new)
    _execute(docs_service.documents().batchUpdate(
        documentId=master_id, body={"requests": requests}))

    reply_id = None
    try:
        reply = _execute(service.replies().create(
            fileId=master_id, commentId=comment_id,
            body={"content": PREFIX + "proposed — " + note},
            fields="id",
        ))
        reply_id = reply.get("id")
    except Exception:
        pass  # the marker edit is the proposal; the reply is a courtesy

    thread = create_thread(
        db, mid, comment_id, relpath, comment["quoted"], old, new, note,
        reply_id, scope_kind="file", scope_ref=relpath,
    )
    return {"thread_id": thread["id"], "file": relpath,
            "pending": form_grammar.render_pending(old, new), "reply_id": reply_id}


GREEN = {"color": {"rgbColor": {"red": 0.13, "green": 0.55, "blue": 0.13}}}
# The changed-word highlights (author request 2026-08-31: a one-word edit
# inside a paragraph-sized form was invisible). COLOR ONLY, never bold or
# italics: the doc settle reads the whole-Doc MARKDOWN export, which
# preserves bold as **…** — a bolded highlight would leak literal
# asterisks into the resolved prose. foregroundColor is proven invisible
# to that export (the green half already round-trips clean).
RED_GONE = {"color": {"rgbColor": {"red": 0.8, "green": 0.1, "blue": 0.1}}}
BLUE_NEW = {"color": {"rgbColor": {"red": 0.07, "green": 0.33, "blue": 0.8}}}


def _word_diff_spans(old: str, new: str) -> tuple[list[tuple[int, int]],
                                                  list[tuple[int, int]]]:
    """Word-level diff of old vs new: two lists of (start16, end16)
    utf-16 offset spans — the words of `old` that do not survive, and
    the words of `new` that were not there. Deterministic (difflib on
    whitespace tokens). When BOTH sides are mostly changed (a rewrite),
    the highlight is noise rather than signal and both lists come back
    empty — but a one-sided change stays highlighted: a cut that
    removes most of the old half is exactly where the red must pop."""
    import difflib
    import re as _re

    old_toks = list(_re.finditer(r"\S+", old))
    new_toks = list(_re.finditer(r"\S+", new))
    if not old_toks or not new_toks:
        return [], []
    # autojunk off: past 200 words it junks every common word ("the",
    # "and"), and a one-word change highlighted hundreds of words.
    sm = difflib.SequenceMatcher(None, [t.group() for t in old_toks],
                                 [t.group() for t in new_toks],
                                 autojunk=False)
    old_spans, new_spans = [], []
    old_changed = new_changed = 0
    for op, i1, i2, j1, j2 in sm.get_opcodes():
        if op == "equal":
            continue
        if i2 > i1:
            old_changed += i2 - i1
            old_spans.append((_utf16_len(old[:old_toks[i1].start()]),
                              _utf16_len(old[:old_toks[i2 - 1].end()])))
        if j2 > j1:
            new_changed += j2 - j1
            new_spans.append((_utf16_len(new[:new_toks[j1].start()]),
                              _utf16_len(new[:new_toks[j2 - 1].end()])))
    if (old_changed * 2 > len(old_toks)) and (new_changed * 2 > len(new_toks)):
        return [], []
    return old_spans, new_spans


def _mark_replace_requests(tab_id: str, start: int, end: int, old: str,
                           new: str) -> list[dict]:
    """Requests turning the span [start,end) (holding `old`) into the
    styled pending form <<old>>{{new}}: old struck through, new green —
    and the DIFF made visible: the words of old that go are red, the
    words of new that arrive are blue. Highlights ride after the base
    styles so they win on their subranges; color only (see RED_GONE).

    `old` is the text AS THE TAB HOLDS IT (rendered — see
    `rendered_text`), never the markdown record: the strikethrough range
    is measured from it, and the old span's own italics stay in the Doc
    untouched so the markdown export gives the record back. `new` is the
    markdown record, and it is RENDERED on the way in (`render_emphasis`):
    the tab shows italics where the record has `*…*`, never the
    asterisks — the author rules on the green half and should see prose
    there (author, 2026-09-06: "The italic showed up incorrectly (with
    stars)") — and the markdown export gives the asterisks back. The
    inserted markers and the new half have italic and bold reset first:
    an insertion inherits the style of the character before it, and a
    paragraph that ends in italics would otherwise export its form as
    `*>>{{…}}*`, which the pending grammar cannot read."""
    form_grammar.assert_no_pending_markers(old, new)
    old16 = _utf16_len(old)
    new, new_styles = render_emphasis(new)
    new16 = _utf16_len(new)
    requests = [
        {"insertText": {"location": {"tabId": tab_id, "index": end},
                        "text": ">>" + "{{" + new + "}}"}},
        {"insertText": {"location": {"tabId": tab_id, "index": start},
                        "text": "<<"}},
        {"updateTextStyle": {
            "range": {"tabId": tab_id, "startIndex": start,
                      "endIndex": start + 4 + old16},
            "textStyle": {"strikethrough": True}, "fields": "strikethrough"}},
        {"updateTextStyle": {
            "range": {"tabId": tab_id, "startIndex": start + 4 + old16,
                      "endIndex": start + 8 + old16 + new16},
            "textStyle": {"foregroundColor": GREEN},
            "fields": "foregroundColor"}},
    ]
    old_spans, new_spans = _word_diff_spans(old, new)
    old_base = start + 2                      # first char of old text
    new_base = start + 4 + old16 + 2          # first char of new text
    for s16, e16 in old_spans:
        requests.append({"updateTextStyle": {
            "range": {"tabId": tab_id, "startIndex": old_base + s16,
                      "endIndex": old_base + e16},
            "textStyle": {"foregroundColor": RED_GONE},
            "fields": "foregroundColor"}})
    for s16, e16 in new_spans:
        requests.append({"updateTextStyle": {
            "range": {"tabId": tab_id, "startIndex": new_base + s16,
                      "endIndex": new_base + e16},
            "textStyle": {"foregroundColor": BLUE_NEW},
            "fields": "foregroundColor"}})
    # Last, after the highlights the request-shape tests pin by position:
    # the two inserted runs take the style of the character before them,
    # so reset emphasis on the markers and the new half — a form written
    # after an italic must never export as `*>>{{…}}*`.
    for s, e in ((start, start + 2),
                 (start + 2 + old16, start + 8 + old16 + new16)):
        requests.append({"updateTextStyle": {
            "range": {"tabId": tab_id, "startIndex": s, "endIndex": e},
            "textStyle": {"italic": False, "bold": False},
            "fields": "italic,bold"}})
    # …and then the new half's own emphasis, as runs, on top of the reset.
    for s16, e16, style in new_styles:
        requests.append({"updateTextStyle": {
            "range": {"tabId": tab_id, "startIndex": new_base + s16,
                      "endIndex": new_base + e16},
            "textStyle": style, "fields": ",".join(style)}})
    return requests


def _unmark_replace_requests(tab_id: str, start: int, tab_old: str,
                             new: str) -> list[dict]:
    """The exact inverse of `_mark_replace_requests` for one form whose
    `<<` sits at doc index `start`: the tail `>>{{new}}` and the head
    `<<` are deleted (tail first, so the head's index still holds) and
    the old span's strikethrough and colour are taken back. Italic and
    bold on the old span were never touched, so they need no restoring."""
    old16 = _utf16_len(tab_old)
    new16 = _utf16_len(rendered_text(new))
    return [
        {"deleteContentRange": {"range": {
            "tabId": tab_id, "startIndex": start + 2 + old16,
            "endIndex": start + 8 + old16 + new16}}},
        {"deleteContentRange": {"range": {
            "tabId": tab_id, "startIndex": start, "endIndex": start + 2}}},
        {"updateTextStyle": {
            "range": {"tabId": tab_id, "startIndex": start,
                      "endIndex": start + old16},
            "textStyle": {"strikethrough": False,
                          "foregroundColor": {"color": {"rgbColor": {}}}},
            "fields": "strikethrough,foregroundColor"}},
    ]


def _mark_insert_requests(tab_id: str, at: int, new: str) -> list[dict]:
    """Requests inserting a green {{new}} paragraph at doc index `at`
    (a paragraph boundary): the critique pass's insertion form. The new
    half is rendered like a replace form's (`render_emphasis`).

    The new paragraph is set to normal text. Docs gives a paragraph made
    by a line break the style of the one it was split from, so an
    insertion after a heading came out as a heading (found 2026-10-02 on
    the first tab an outside caller built from its `# title` down)."""
    form_grammar.assert_no_pending_markers("", new)
    new, new_styles = render_emphasis(new)
    text = "\n" + "{{" + new + "}}"
    requests = [
        {"insertText": {"location": {"tabId": tab_id, "index": at},
                        "text": text}},
        # Before the text styles, never after: applying a named style
        # resets the paragraph's text to that style's own colour, which
        # took the green off every insertion (seen 2026-10-02).
        {"updateParagraphStyle": {
            "range": {"tabId": tab_id, "startIndex": at + 1,
                      "endIndex": at + _utf16_len(text)},
            "paragraphStyle": {"namedStyleType": "NORMAL_TEXT"},
            "fields": "namedStyleType"}},
        {"updateTextStyle": {
            "range": {"tabId": tab_id, "startIndex": at + 1,
                      "endIndex": at + _utf16_len(text)},
            "textStyle": {"foregroundColor": GREEN},
            "fields": "foregroundColor"}},
        {"updateTextStyle": {
            "range": {"tabId": tab_id, "startIndex": at + 1,
                      "endIndex": at + _utf16_len(text)},
            "textStyle": {"italic": False, "bold": False},
            "fields": "italic,bold"}},
    ]
    base = at + 3                              # first char after "\n{{"
    for s16, e16, style in new_styles:
        requests.append({"updateTextStyle": {
            "range": {"tabId": tab_id, "startIndex": base + s16,
                      "endIndex": base + e16},
            "textStyle": style, "fields": ",".join(style)}})
    return requests


def pending_write_order(threads: list[dict]) -> list[dict]:
    """Surgical-write order for a producer's accepted threads: higher
    anchors first (so earlier indices stay valid); at the same
    anchor, inserts BEFORE replaces.

    Replacing paragraph n wraps it as <<old>>{{new}}. An insert after
    n then locates the pristine paragraph text via substring search —
    which matches inside the wrapped form and plants {{insert}} between
    `old` and `>>`, corrupting the pending grammar. Inserts must land
    first while the anchor text is still verbatim.

    The descending order is also half of the twins invariant: see
    `_occurrence`, which is correct only because of it."""
    def anchor_of(t):
        return (loads(t.get("metadata"), {}) or {}).get("anchor_paragraph", 0)

    return sorted(
        threads,
        key=lambda t: (-anchor_of(t), 0 if t["proposed_old"] == "" else 1),
    )


_CUT = "\x00"   # a marker no manuscript text holds


def _occurrence(paragraphs: list[str], n: int, needle: str,
                within: str = "") -> int:
    """The occurrence index of unit `n`'s own text, counted in the SAME
    universe `_locate_in_tab` searches.

    That universe is SUBSTRING matches in the tab's joined text — not
    paragraphs equal to the needle. The distinction is the whole of this
    function's correctness. Counting paragraph EQUALITY agrees with the
    locator only while no paragraph strictly CONTAINS another
    paragraph's whole text; a refrain that also opens a longer paragraph
    breaks that, and this manuscript is full of refrains. Where the two
    counts diverge, the writer plants each form in the WRONG paragraph
    and the read-back proof cannot see it — the form IS present, just
    not where it belongs — so the resolve resolves every thread `cleaned`
    and the manuscript is silently corrupted. A silent wrong write is
    strictly worse than the loud nesting failure this parameter exists
    to fix, so the counting universe is matched exactly.

    So: rebuild the text the tab holds, find where unit `n` starts in
    it, and count the matches that BEGIN before that — which is exactly
    how many the locator will step over on its way there.

    Computed from the LOCAL paragraph list, which is byte-identical to
    the tab because the levelling `push_doc` has just put it there, and
    correct only in company with the DESCENDING write order: when unit n
    is written, every paragraph before it is still pristine, so a match
    before it is still where it was. Paragraphs AFTER n may already be
    wrapped — their old text still occurs inside the wrapper — but they
    sit past n and cannot shift a lower occurrence index. Descending
    order and occurrence-from-original are jointly correct or not at all
    (design-filter-doc-settle §9.3)."""
    if n <= 0 or not needle:
        return 0
    # `within` (a strip line's form, `comic.paragraph_at`): the text of
    # paragraph n before the needle, so the count starts at the needle
    # itself and not at the paragraph — a panel's paragraph holds several
    # short lines, and the same words may be said twice in it.
    # Counted in the RENDERED universe — the tab's text has no emphasis
    # markers (see `rendered_text`), and the writer searches it for the
    # rendered needle when the raw one is not there. A plain paragraph
    # renders to itself, so the count is unchanged where no markup is.
    raw_paragraphs = paragraphs
    paragraphs = [rendered_text(p) for p in paragraphs]
    needle = rendered_text(needle)
    full = "".join(p + "\n" for p in paragraphs)
    start = sum(len(p) + 1 for p in paragraphs[: n - 1])
    if within:
        # Where the cut falls once the WHOLE paragraph is rendered: a cut
        # inside `*…*` renders differently on its own (the marks would not
        # pair), so a marker is rendered with the paragraph instead.
        raw = raw_paragraphs[n - 1] if n <= len(raw_paragraphs) else ""
        if raw.startswith(within):
            shown = rendered_text(within + _CUT + raw[len(within):])
            start += shown.index(_CUT) if _CUT in shown else len(rendered_text(within))
        else:
            start += len(rendered_text(within))
    count, at = 0, full.find(needle)
    while 0 <= at < start:
        count += 1
        at = full.find(needle, at + 1)
    return count


def _insertion_anchor(paragraphs: list[str], n: int) -> tuple[int, str]:
    """The unit an insertion after paragraph `n` anchors on, and its
    text, as the TAB holds it: the derived illustration embed lines are
    peeled off (the push strips them — the tab shows only the
    `[Illustration: …]` tag), and a unit that was nothing but embeds
    hands the anchor back to the paragraph before it (it-816cd7998fec:
    an essay ending on an illustration took no footnote definitions)."""
    from .revisions import peel_embed_suffix

    while n > 0:
        core = peel_embed_suffix(paragraphs[n - 1])[0].strip()
        if core:
            return n, core
        n -= 1
    return 0, ""


def paragraph_core(paragraph: str) -> str:
    """A paragraph as the tab holds its text: the derived illustration
    embed lines peeled off, outer whitespace dropped. What an
    insertion's `anchor_text` is compared with."""
    from .revisions import peel_embed_suffix

    return peel_embed_suffix(paragraph)[0].strip()


def heading_above(paragraphs: list[str], n: int) -> str:
    """The title of the nearest heading at or above paragraph `n`
    (1-based), without its `#` marks; "" when there is none."""
    from .revisions import _nearest_heading

    if n <= 0 or not paragraphs:
        return ""
    return _nearest_heading(paragraphs, n - 1) or ""


def anchor_index(paragraphs: list[str], anchor_text: str,
                 hint: int = 0) -> int:
    """The 1-based paragraph whose text is `anchor_text` (an insertion
    record's anchor), found by its words and not by its number. Of two
    identical paragraphs the one nearest `hint` (the number counted at
    staging) wins. Raises LookupError when no paragraph reads so."""
    hits = [i for i, p in enumerate(paragraphs, 1)
            if paragraph_core(p) == anchor_text]
    if not hits:
        raise LookupError("the paragraph it follows is no longer in the "
                          f"file: «{anchor_text[:70]}»")
    return min(hits, key=lambda i: (abs(i - (hint or 0)), i))


def _locate_form(t: dict, paragraphs: list[str], docs_service,
                 master_id: str, tab_id: str,
                 local: list[str] | None = None,
                 to_tab: dict[int, int] | None = None,
                 strip_at: tuple[int, str] | None = None
                 ) -> tuple[list[dict], str]:
    """The batchUpdate requests that plant thread `t`'s pending form in
    the tab as it stands now, and the old half as the tab holds it
    ("" for an insertion). Raises LookupError when it cannot be placed.

    An insertion is placed after the paragraph its record names by TEXT
    (`anchor_text`); only a record staged before that was kept falls
    back to the paragraph number. `paragraphs` is the tab as it stands;
    when it carries other forms (`write_pending_forms(in_place=…)`),
    `local` is the file's paragraphs and `to_tab` maps a file paragraph
    to its place among the tab's. `strip_at` (a comic strip's line form,
    `strip_anchors`): the file paragraph the line sits in and that
    paragraph's text before the old words, which take the place of the
    anchor paragraph (a strip's anchor is its line's unit, not a
    paragraph)."""
    meta = loads(t.get("metadata"), {}) or {}
    n = meta.get("anchor_paragraph", 0) or 0
    within = ""
    if strip_at is not None:
        n, within = strip_at
    local = paragraphs if local is None else local

    def tab_n(k: int) -> int:
        if to_tab is None or k == 0:
            return k
        if k not in to_tab:
            raise LookupError(f"paragraph {k} of the file is not level "
                              "with the tab")
        return to_tab[k]

    # One read of the tab for every search below: nothing is written
    # between them.
    runs = _tab_runs(docs_service, master_id, tab_id)
    if t["proposed_old"]:
        old = t["proposed_old"]
        n = tab_n(n)
        occurrence = _occurrence(paragraphs, n, old, within)
        # Exactness first — a tab holding the raw bytes (nothing
        # rendered) is the record's own text. Then the RENDERED
        # form: the importer turned the paragraph's emphasis into
        # formatting, and the text runs carry no asterisks. The
        # fallback is explicit here rather than hidden in the
        # locator, because `_locate_in_tab`'s law is exactness
        # and every other caller means it literally.
        tab_old = old
        span = _locate_in_tab(docs_service, master_id, tab_id, old,
                              occurrence, runs=runs)
        if span is None and rendered_text(old) != old:
            tab_old = rendered_text(old)
            span = _locate_in_tab(docs_service, master_id, tab_id,
                                  tab_old, occurrence, runs=runs)
        if span is None:
            raise LookupError("old text not found verbatim in the tab")
        return (_mark_replace_requests(tab_id, span[0], span[1], tab_old,
                                       t["proposed_new"]), tab_old)
    if meta.get("anchor_text"):
        n = anchor_index(local, meta["anchor_text"], n)
    if n > len(local):
        raise LookupError(f"anchor paragraph {n} out of range")
    n, anchor = _insertion_anchor(local, n)
    if n == 0:
        at = 1  # tab body start
    else:
        n = tab_n(n)
        if to_tab is not None:
            # Another producer's additions already after this paragraph
            # stay first: the new one goes after the last of them.
            while n < len(paragraphs) and not form_grammar.strip_pending(
                    paragraphs[n])[0].strip():
                n += 1
                anchor = paragraphs[n - 1]
        span = _locate_in_tab(
            docs_service, master_id, tab_id, anchor,
            _occurrence(paragraphs, n, anchor), runs=runs)
        if span is None and tab_anchor_text(anchor) != anchor:
            # A stanza (hard breaks), an italic paragraph (an
            # illustration caption), or a heading: the tab holds it
            # rendered — same fallback the replace path takes, plus the
            # heading marker the importer turned into style.
            span = _locate_in_tab(
                docs_service, master_id, tab_id, tab_anchor_text(anchor),
                _occurrence(paragraphs, n, anchor), runs=runs)
        if span is None:
            raise LookupError("anchor paragraph not found "
                              "verbatim in the tab")
        at = span[1]
    return _mark_insert_requests(tab_id, at, t["proposed_new"]), ""


_LEVEL_HOLDS = (
    ("conflicts", "changed both locally and in the Doc since the last "
                  "sync — settle that by hand first"),
    ("missing", "has no section in the master Doc export — its tab is "
                "gone"),
    ("marked", "carries pending forms on disk (mid-settle)"),
    ("sidecar_unparsable", "came back from the Doc unparsable"),
    ("strip_unparsable", "is a comic strip whose panels came back from the "
                         "Doc run together"),
    ("unterminated", "has a form in its tab that lost a marker (<<, >>, "
                     "{{ or }}); mend or remove it in the Doc first"),
)


def level_from_doc(db: Database, manuscript: dict, relpath: str, service,
                   docs_service, bridge: DocBridge | None = None
                   ) -> dict | None:
    """Pull `relpath` down first when it is checked out, so a producer
    that reads the local file and then stages into the tab works from
    the Doc's text. Without this, `write_pending_forms`' levelling push
    would overwrite prose the author edited only in the tab. Returns
    the pull report, or None when the file was not checked out. Raises
    LookupError when the pull could not bring the file level (edited on
    both sides, tab gone, marked on disk, sidecar unparsable), naming
    what the author must do; no caller proceeds on a two-sided edit."""
    entry = doc_status(db, manuscript).get(relpath)
    if not (isinstance(entry, dict) and entry.get("checked_out")):
        return None
    pulled = pull_doc(db, manuscript, query=relpath, service=service,
                      docs_service=docs_service, with_comments=False,
                      bridge=bridge)
    for key, why in _LEVEL_HOLDS:
        if relpath in (pulled.get(key) or []):
            raise LookupError(
                f"{relpath} {why}"
                + (" — run 'doc pull' once it is settled."
                   if key == "conflicts" else ""))
    return pulled


def strip_anchors(text: str, threads: list[dict]) -> dict[str, tuple[int, str]]:
    """thread id → (file paragraph, text before the old words) for each
    thread that is a comic strip line's form (`metadata.strip`), read from
    the file as it is now; {} for a file that is not a strip. A thread
    whose line is gone is left out: `passes.compose_marked_text`'s drift
    check, which every producer runs before writing, has said so."""
    from . import comic
    if not comic.is_strip_text(text):
        return {}
    out = {}
    for t in threads:
        where = (loads(t.get("metadata"), {}) or {}).get("strip")
        if not where:
            continue
        line = comic.find_recorded(text, where)
        if line is None:
            continue
        out[t["id"]] = comic.paragraph_at(
            text, comic.offset_of(text, line, int(where.get("at") or 0)))
    return out


def write_pending_forms(db: Database, manuscript: dict, file: str,
                        threads: list[dict], service, docs_service,
                        bridge: DocBridge | None = None,
                        atomic: bool = False,
                        in_place: dict | None = None) -> dict:
    """Render every thread it is GIVEN into `file`'s Doc tab as a
    pending form (critique design §6.3 step 3). The tab is first brought
    level with the local file (a plain push, since the local file is
    pristine), then each span is marked surgically, last-to-first so
    earlier indices stay valid, and located by OCCURRENCE INDEX so two
    identical old halves land in their own paragraphs (§9.3). Local
    keeps OLD. Returns {written, failed:[(thread, reason)]}.

    Two producers now: `critique write` and `filter push`. Neither is
    named in the signature — the threads arrive as an argument and the
    caller owns their state transitions — which is why this took a
    rename and not an `origin_type` parameter.

    `atomic` (the directive road): every form is located before any is
    written, and a failure after writing takes the written ones back
    out — the file's forms land together or `written` is empty.

    `in_place` (from `in_place_view`): the tab already carries other
    forms, so there is no levelling push (it would wipe them); the new
    forms are marked in the tab as it stands, located through the
    view's tab paragraphs and its file-to-tab paragraph map."""
    from .revisions import _paragraphs

    bridge = bridge or manuscript_bridge(manuscript)
    level = None if in_place else push_doc(
        db, manuscript, file, service=service, docs_service=docs_service,
        bridge=bridge)
    meta = _mapping(db, manuscript)
    links = meta.get(bridge.meta_key, {})
    master_id = links.get("_master_id")
    tab_id = (links.get(file) or {}).get("tab_id")
    if not (master_id and tab_id):
        raise LookupError(f"'{file}' has no tab in the master Doc")
    text = (bridge.root / file).read_text(encoding="utf-8")
    paragraphs = _paragraphs(text)
    # A strip's forms are placed in the text as the tab holds it: the push
    # strips the picture embed lines, so they must not count (a word of a
    # file name would shift the occurrence).
    strip_at = strip_anchors(strip_embed_lines(text), threads)
    if strip_at:
        paragraphs = _paragraphs(strip_embed_lines(text))
    if strip_at and in_place:
        raise LookupError(f"'{file}' is a comic strip whose tab already has "
                          "forms out; merge them before staging more")
    local, to_tab = None, None
    if in_place:
        local, to_tab = paragraphs, in_place["to_tab"]
        paragraphs = in_place["paragraphs"]
    # EVERY thread handed in is written. The caller chooses the set and
    # owns the state transitions — which is what the two producers now
    # need to differ about: `critique write` sends its accepted threads,
    # and `filter push` sends the untriaged proposals too, because on
    # the Doc road the tab IS the review surface. A state filter in here
    # would silently drop half of one producer's push.
    ordered = pending_write_order(threads)
    written, failed = [], []
    tab_old_of: dict[str, str] = {}     # thread id → the old text AS THE TAB HOLDS IT
    if atomic:
        # All or nothing (it-816cd7998fec): locate EVERY form on the
        # levelled, still-pristine tab before writing any. One that
        # cannot be placed means none is written — a footnote anchor
        # without its definition is a marker pointing nowhere.
        misses = []
        for t in ordered:
            try:
                _locate_form(t, paragraphs, docs_service, master_id, tab_id,
                             local, to_tab, strip_at.get(t["id"]))
            except Exception as err:  # noqa: BLE001 — collected, reported
                misses.append((t, str(err)))
        if misses:
            missed = {t["id"] for t, _ in misses}
            return {"written": [], "url": tab_url(master_id, tab_id),
                    "failed": misses + [
                        (t, "not written: another form of this file could "
                            "not be placed, and a file's forms land "
                            "together or not at all")
                        for t in ordered if t["id"] not in missed]}
    for t in ordered:
        try:
            requests, tab_old = _locate_form(t, paragraphs, docs_service,
                                             master_id, tab_id, local,
                                             to_tab, strip_at.get(t["id"]))
            if tab_old:
                tab_old_of[t["id"]] = tab_old
            _execute(docs_service.documents().batchUpdate(
                documentId=master_id, body={"requests": requests}))
            written.append(t)
        except Exception as err:  # noqa: BLE001 — per-thread, keep going
            failed.append((t, str(err)))
    # Read-back proof: every written form must be present verbatim — in
    # the tab's TEXT, which holds the old half as the tab renders it.
    full = "".join(c for _, c in _tab_runs(docs_service, master_id, tab_id))
    for t in list(written):
        tab_old = tab_old_of.get(t["id"], t["proposed_old"])
        tab_new = rendered_text(t["proposed_new"])
        form = (form_grammar.render_pending(tab_old, tab_new)
                if tab_old else form_grammar.render_insertion(tab_new))
        if form not in full:
            written.remove(t)
            failed.append((t, "read-back: form not found after write"))
    # The export proof, for forms either half of which carried markup:
    # the resolve reads the tab back through the MARKDOWN export and
    # matches each form's old half to the record byte for byte, and takes
    # the new half from there as final. A form the writer placed by its
    # rendered text, or whose new half it rendered, is only good if that
    # export gives the markdown back — italics inside a struck-through
    # span are the exporter's business, not ours to assume. One export
    # per push, only when it is needed; a form the export cannot
    # reproduce is taken back out, exactly, and reported — never left in
    # the tab for a resolve to mis-read.
    # Inserted paragraphs carry no spacing of their own (the writer sets
    # NORMAL_TEXT, which resets it), and Google's markdown export joins
    # an unspaced paragraph to the next with a hard break: an addition
    # read in that state is no own-line form, and the export proof below
    # took a heading addition back out (2026-10-30, live). Space first,
    # then prove (found 2026-10-02: a tab built from its title down by
    # additions only, which no resolve could read either).
    if any(not t["proposed_old"] for t in written):
        try:
            apply_tab_spacing(docs_service, master_id, tab_id,
                              doc_spacing(manuscript))
        except Exception:  # noqa: BLE001 — spacing is re-applied by resolve
            pass
    rendered = [t for t in written
                if tab_old_of.get(t["id"], t["proposed_old"]) != t["proposed_old"]
                or rendered_text(t["proposed_new"]) != t["proposed_new"]]
    if rendered:
        try:
            fetched = tab_marked_markdown(db, manuscript, file, service,
                                          docs_service, bridge)
            forms = form_grammar.pending_forms(fetched.get("marked") or "")
        except Exception as err:  # noqa: BLE001 — proof unavailable is failure
            forms, err_text = None, str(err)
        for t in rendered:
            ok = forms is not None and any(
                f["old"] == t["proposed_old"] and f["new"] == t["proposed_new"]
                and (f["kind"] == "replace") == bool(t["proposed_old"])
                for f in forms)
            if ok:
                continue
            tab_old = tab_old_of.get(t["id"], t["proposed_old"])
            if not tab_old:
                # An insertion the export cannot give back: leave it and
                # report — there is no exact inverse for a form with no
                # old half, and the resolve collapses an unmatched
                # insertion to nothing rather than to wrong text.
                written.remove(t)
                failed.append((t, "export proof: the markdown export does "
                                  "not give this insertion back verbatim "
                                  "(inline markup) — left in the tab"))
                continue
            form = form_grammar.render_pending(tab_old,
                                              rendered_text(t["proposed_new"]))
            span = _locate_in_tab(docs_service, master_id, tab_id, form)
            if span is not None:
                _execute(docs_service.documents().batchUpdate(
                    documentId=master_id,
                    body={"requests": _unmark_replace_requests(
                        tab_id, span[0], tab_old, t["proposed_new"])}
                ))
            written.remove(t)
            failed.append((t, "export proof: the markdown export does not "
                              "give this paragraph's old half back verbatim "
                              "(inline markup) — form taken back out"
                           if forms is not None else
                           f"export proof unavailable ({err_text}) — form "
                           "taken back out"))
    if atomic and failed:
        # A form failed AFTER writing (read-back, export proof): take
        # every form this call planted back out IN PLACE — markers and
        # inserted text only, never a rebuild, so no margin comment on
        # the tab is lost or orphaned. Document order (ascending anchor),
        # as `settle_forms_in_tab` wants; a form not in the tab (never
        # written, or already taken out) is simply not found.
        # record_base=False: the levelling push at the top of this call
        # already recorded what the tab holds (including any paragraph
        # held for an open comment). Re-hashing the local file here would
        # claim local IS the base while the tab still carries held old
        # text — the next pull would read that as doc-ahead and wipe the
        # author's local edit.
        outcomes = [{"old": tab_old_of.get(t["id"], t["proposed_old"]),
                     "new": t["proposed_new"], "keep": "old"}
                    for t in reversed(ordered)]
        faults = settle_forms_in_tab(db, manuscript, file, outcomes,
                                     docs_service, bridge=bridge,
                                     record_base=False)
        failed += [(t, "taken back out: another form of this file failed, "
                       "and a file's forms land together or not at all")
                   for t in written]
        failed += [(t, f"rollback: {fault}") for fault in faults
                   for t in ordered[:1]]
        written = []
    return {"written": written, "failed": failed,
            "url": tab_url(master_id, tab_id), "level": level or {}}


def settled_form_outcomes(db: Database, manuscript_id: str,
                          relpath: str) -> list[dict]:
    """`settle_forms_in_tab` outcomes for the forms this file's record
    has already SETTLED — rows in 'cleaned' (keep the new half) or
    'declined' (keep the old) — so that a form still standing in the tab
    after its verdict came in can be taken out in place
    (it-459f2c04ef77). A row whose form matches one still 'written' is
    left out: that form in the tab is the pending one, and only its own
    resolve may settle it."""
    rows = db.all(
        "SELECT state, proposed_old, proposed_new FROM doc_threads "
        "WHERE manuscript_id = ? AND file = ? "
        "AND state IN ('cleaned', 'declined', 'stale', 'written') "
        "ORDER BY created_at, id", (manuscript_id, relpath))

    def key(r) -> tuple[str, str]:
        old = r["proposed_old"] or ""
        return (old, "" if old else (r["proposed_new"] or ""))

    pending = {key(r) for r in rows if r["state"] == "written"}
    return [{"old": r["proposed_old"] or "", "new": r["proposed_new"] or "",
             "keep": "new" if r["state"] == "cleaned" else "old"}
            for r in rows
            if r["state"] != "written" and any(key(r))
            and key(r) not in pending]


def form_news(db: Database, manuscript_id: str, relpath: str) -> list[str]:
    """The new halves of every form this file's record knows — what
    `form_grammar.form_remnants` may strip a stray `}}` after."""
    return [r["proposed_new"] for r in db.all(
        "SELECT proposed_new FROM doc_threads WHERE manuscript_id = ? "
        "AND file = ? AND COALESCE(proposed_new, '') != ''",
        (manuscript_id, relpath))]


def _half_form(full: str, outcome: dict) -> bool:
    """True when a marker of this outcome's form is still in the tab
    text without its partner: `<<old` or `old>>` for a replacement,
    `{{new` or `new}}` for any form."""
    olds = ({outcome["old"], rendered_text(outcome["old"])}
            if outcome.get("old") else set())
    news = ({outcome["new"], rendered_text(outcome["new"])}
            if outcome.get("new") else set())
    return (any(f"<<{o}" in full or f"{o}>>" in full for o in olds if o)
            or any(f"{{{{{n}" in full or f"{n}}}}}" in full
                   for n in news if n))


def settle_forms_in_tab(db: Database, manuscript: dict, file: str,
                        outcomes: list[dict], docs_service,
                        bridge: DocBridge | None = None,
                        record_base: bool = True,
                        base_text: str | None = None,
                        remnants=()) -> list[str]:
    """Take SOME forms out of a tab, each to the half its resolve chose,
    and leave every other form in the tab exactly as it stands.

    A resolve normally ends with a rebuild push, which clears every
    marker at once. That push is held while another producer's forms
    are still out in the tab (`forms_pending`), and a rebuild would wipe
    them if it were not — so a resolve that settles only ITS OWN forms
    (`api.resolve_revisions`, docs/outside-caller-design.md §5) cannot
    use it. Leaving its settled forms in the tab is not an option
    either: the other producer's resolve reads the tab back and
    collapses every form it does not own to the OLD half, which would
    undo, in the local file, text this resolve has already landed.

    `outcomes` are {old, new, keep}: `old` the record's old half (''
    for an insertion), `new` the new half as the markdown export gave it
    (the author's wording), `keep` 'new' or 'old'. They are handled in
    the order given — document order, so that of two identical forms
    the first outcome meets the first form. Only markers and the losing
    half are deleted; the kept half stays where it is with its own
    emphasis, and loses the strikethrough and the colour. A form the
    author already took the markers off is simply not found, which is
    not a fault. Returns the faults, as sentences; empty when the tab
    holds none of these forms any more — and then the local file is
    recorded as the tab's agreed base, as a push would.

    In place, always — never a rebuild — so a comment anchored on any
    text that stays keeps its anchor (it-459f2c04ef77). `base_text`
    records THAT text as the agreed base instead of the local file: the
    resolved tab text, when the local file carries an edit the tab has
    not seen and must stay ahead of it. `record_base=False` records
    nothing (a caller about to push records its own). `remnants` are new
    halves whose stray closing `}}` — left when the author hand-resolved
    a form by deleting only `<<old>>{{` — is deleted as well."""
    import hashlib

    bridge = bridge or manuscript_bridge(manuscript)
    meta = _mapping(db, manuscript)
    links = meta.get(bridge.meta_key, {})
    master_id = links.get("_master_id")
    tab_id = (links.get(file) or {}).get("tab_id")
    if not (master_id and tab_id):
        raise LookupError(f"'{file}' has no tab in the master Doc")

    def tab_text() -> str:
        return "".join(c for _, c in _tab_runs(docs_service, master_id,
                                               tab_id))

    def find_form(full: str, outcome: dict) -> tuple[str, str, str] | None:
        """(head, kept-or-dropped old, tail) AS THE TAB HOLDS THEM: the
        form is head + old + tail-with-new, located by its old half for
        a replacement and by its new half for an insertion."""
        if outcome["old"]:
            for tab_old in (outcome["old"], rendered_text(outcome["old"])):
                at = full.find(f"<<{tab_old}>>")
                if at < 0:
                    continue
                after = at + len(tab_old) + 4
                if not full.startswith("{{", after):
                    return "<<", tab_old, ">>"      # green half deleted
                close = full.find("}}", after + 2)
                # The closer must be this form's own: a form that lost
                # its `}}` otherwise borrowed the next form's, and the cut
                # took both (2026-10-30). Another form opening first means
                # this one has none.
                if close < 0 or "<<" in full[after + 2:close] \
                        or "{{" in full[after + 2:close]:
                    return None
                return "<<", tab_old, full[after - 2: close + 2]
            return None
        for tab_new in (outcome["new"], rendered_text(outcome["new"])):
            if f"{{{{{tab_new}}}}}" in full:
                return "{{", "", tab_new + "}}"
        return None

    faults: list[str] = []
    shown = {s for n in remnants if n for s in (n, rendered_text(n))}
    if shown:
        full = tab_text()
        # Last to first, so the text before each remnant is unchanged
        # when it is located: the tab text up to and including the `}}`
        # ends at the remnant's doc index, whatever repeats before it.
        for close, _ in reversed(form_grammar.form_remnants(full, shown)):
            span = _locate_in_tab(docs_service, master_id, tab_id,
                                  full[:close + 2])
            if span is not None:
                _execute(docs_service.documents().batchUpdate(
                    documentId=master_id, body={"requests": [
                        {"deleteContentRange": {"range": {
                            "tabId": tab_id, "startIndex": span[1] - 2,
                            "endIndex": span[1]}}}]}))
    if outcomes:
        full = tab_text()
        outcomes = [o for o in outcomes if find_form(full, o) is not None]
    for outcome in outcomes:
        # One read per form: the tab as it stands after the last write,
        # searched for the form and then located in that same read.
        runs = _tab_runs(docs_service, master_id, tab_id)
        found = find_form("".join(c for _, c in runs), outcome)
        if found is None:
            continue
        head, tab_old, tail = found
        form = head + tab_old + tail
        span = _locate_in_tab(docs_service, master_id, tab_id, form,
                              runs=runs)
        if span is None:
            faults.append(f"a form on «{clamp(outcome['old'] or outcome['new'])}» "
                          "could not be located in the tab")
            continue
        start, end = span

        def cut(a: int, b: int) -> dict:
            return {"deleteContentRange": {"range": {
                "tabId": tab_id, "startIndex": a, "endIndex": b}}}

        old16 = _utf16_len(tab_old)
        if outcome["old"] and outcome["keep"] == "new" and tail != ">>":
            # <<old>>{{new}} → new: the closing braces, then everything
            # up to and including the opening ones.
            requests = [cut(end - 2, end), cut(start, start + old16 + 6)]
            kept = (start, end - old16 - 8)
        elif outcome["old"]:
            # → old: the tail (>>, and the green half when it is still
            # there), then the opening marker.
            requests = [cut(start + 2 + old16, end), cut(start, start + 2)]
            kept = (start, start + old16)
        elif outcome["keep"] == "new":
            requests = [cut(end - 2, end), cut(start, start + 2)]
            kept = (start, end - 4)
        else:
            # A declined insertion leaves with the paragraph break the
            # writer put in front of it.
            requests = [cut(start - 1 if start > 1 else start, end)]
            kept = None
        if kept and kept[1] > kept[0]:
            requests.append({"updateTextStyle": {
                "range": {"tabId": tab_id, "startIndex": kept[0],
                          "endIndex": kept[1]},
                "textStyle": {}, "fields": "strikethrough,foregroundColor"}})
        heading = (re.match(r"(#{1,6}) ", tail) if not outcome["old"]
                   and outcome["keep"] == "new" else None)
        if heading and kept:
            # An accepted heading addition becomes a heading: the writer
            # planted `{{## Title}}` as text in a NORMAL_TEXT paragraph,
            # and unwrapping it left a paragraph reading "## Title"
            # (2026-10-30, discernment.md).
            marks = heading.end()
            requests += [
                cut(kept[0], kept[0] + marks),
                {"updateParagraphStyle": {
                    "range": {"tabId": tab_id, "startIndex": kept[0],
                              "endIndex": kept[0] + 1},
                    "paragraphStyle": {
                        "namedStyleType": f"HEADING_{len(heading.group(1))}"},
                    "fields": "namedStyleType"}}]
        _execute(docs_service.documents().batchUpdate(
            documentId=master_id, body={"requests": requests}))
    # Read-back: none of these forms may still be in the tab, whole or
    # in part. A form with a marker gone is not "settled": it was left
    # half removed, and the resolve said the tab was clean (2026-10-30).
    full = tab_text()
    for outcome in outcomes:
        if find_form(full, outcome) is not None:
            faults.append(f"a form on «{clamp(outcome['old'] or outcome['new'])}» "
                          "is still in the tab")
        elif _half_form(full, outcome):
            faults.append(f"a form on «{clamp(outcome['old'] or outcome['new'])}» "
                          "is still in the tab, half removed")
    if not faults and record_base:
        path = bridge.root / file
        local = strip_embed_lines(normalize_markdown(
            base_text if base_text is not None
            else path.read_text(encoding="utf-8")))
        entry = links[file]
        entry["pushed_hash"] = hashlib.sha256(local.encode()).hexdigest()[:16]
        entry["checked_out"] = True
        _save_mapping(db, manuscript, meta)
    return faults


def _tab_paragraph_texts(docs_service, master_id: str,
                         tab_id: str) -> list[str]:
    """Non-empty paragraph strings from a tab (table cells included),
    Docs trailing newlines stripped. Blank separator paragraphs
    (transplant skips them on push) are omitted — callers that need
    markdown structure must rejoin with `\\n\\n`."""
    doc = master_doc(docs_service, master_id)
    out: list[str] = []

    def walk(tabs):
        for tab in tabs:
            if tab.get("tabProperties", {}).get("tabId") == tab_id:
                body = tab.get("documentTab", {}).get("body", {}).get(
                    "content", [])
                for item in _paragraphs_in_body(body):
                    paragraph = item.get("paragraph") or {}
                    text = "".join(
                        el.get("textRun", {}).get("content", "")
                        for el in paragraph.get("elements", [])
                        if "textRun" in el)
                    text = text.rstrip("\n")
                    if text.strip():
                        out.append(text)
            walk(tab.get("childTabs", []))
    walk(doc.get("tabs", []))
    return out


def critique_tab_text(db: Database, manuscript: dict, file: str,
                      docs_service, bridge: DocBridge | None = None) -> str:
    """The tab's current text as markdown paragraphs (the resolve verb
    reads the author's post-edits from the pending forms here).

    Docs API runs end each paragraph with a single `\\n` and push skips
    blank separator paragraphs (to avoid double Doc spacing). Joining
    runs raw would collapse every essay into one `_paragraphs` blob on
    resolve — rejoin non-empty paragraphs with `\\n\\n` so structure
    survives the round trip (markdown export does the same on pull)."""
    bridge = bridge or manuscript_bridge(manuscript)
    meta = _mapping(db, manuscript)
    links = meta.get(bridge.meta_key, {})
    master_id = links.get("_master_id")
    tab_id = (links.get(file) or {}).get("tab_id")
    if not (master_id and tab_id):
        raise LookupError(f"'{file}' has no tab in the master Doc")
    paras = _tab_paragraph_texts(docs_service, master_id, tab_id)
    return "\n\n".join(paras) + ("\n" if paras else "")


def _replace_pending(db: Database, manuscript: dict, thread: dict,
                     replacement: str, service, docs_service,
                     bridge: DocBridge) -> bool:
    """Replace a thread's exact pending span with `replacement` in the
    Doc tab, clear the track-changes styling, and mirror the outcome
    into the local file. Exactness is law: returns False (stale) when
    the span is not found verbatim."""
    meta = _mapping(db, manuscript)
    links = meta.get(bridge.meta_key, {})
    master_id = links.get("_master_id")
    tab_id = (links.get(thread["file"]) or {}).get("tab_id")
    if not (master_id and tab_id):
        return False
    # Structure-exact, content-flexible: the OLD half must match the
    # record verbatim (it is what gets deleted), but the author may have
    # edited the {{new}} half in place — a modified acceptance, honored
    # exactly like the beat loop's (their text wins; the diff is
    # evidence).
    prefix = f"<<{thread['proposed_old']}>>"
    runs = _tab_runs(docs_service, master_id, tab_id)
    full = "".join(content for _, content in runs)
    at = full.find(prefix)
    if at < 0 or not full[at + len(prefix):].startswith("{{"):
        return False
    close = full.find("}}", at + len(prefix) + 2)
    # This form's own closer, or there is no form: an unterminated one
    # reached the next form's closer, and the approval wrote both forms'
    # text over the paragraph (2026-10-30).
    between = full[at + len(prefix) + 2:close]
    if close < 0 or "<<" in between or "{{" in between:
        return False
    actual_new = full[at + len(prefix) + 2: close]
    # The tab holds the new half RENDERED (its emphasis as formatting), so
    # the record's markdown is compared through the same map; only a
    # difference beyond that is the author's own rewording.
    if replacement == thread["proposed_new"] \
            and actual_new != rendered_text(replacement):
        import json as _json

        from .db import loads as _loads

        meta = _loads(thread.get("metadata"), {}) or {}
        meta["original_new"] = thread["proposed_new"]
        db.update("doc_threads", thread["id"],
                  {"proposed_new": actual_new,
                   "metadata": _json.dumps(meta)})
        replacement = actual_new
    pending = full[at: close + 2]
    span = _locate_in_tab(docs_service, master_id, tab_id, pending)
    if span is None:
        return False
    start, end = span
    requests = [
        {"deleteContentRange": {"range": {
            "tabId": tab_id, "startIndex": start, "endIndex": end}}},
        {"insertText": {"location": {"tabId": tab_id, "index": start},
                        "text": replacement}},
        {"updateTextStyle": {
            "range": {"tabId": tab_id, "startIndex": start,
                      "endIndex": start + _utf16_len(replacement)},
            "textStyle": {}, "fields": "strikethrough,foregroundColor"}},
    ]
    _execute(docs_service.documents().batchUpdate(
        documentId=master_id, body={"requests": requests}))

    # Read-back verification (ratified: equivalence or loud failure).
    runs = _tab_runs(docs_service, master_id, tab_id)
    if pending in "".join(content for _, content in runs):
        return False

    # Mirror into the local file: canonical text was the OLD half all
    # along, so approval replaces old→final there; a revert needs no
    # local change (local never held the proposal).
    path = bridge.root / thread["file"]
    if path.exists() and replacement != thread["proposed_old"]:
        text = path.read_text(encoding="utf-8")
        if thread["proposed_old"] in text:
            path.write_text(
                text.replace(thread["proposed_old"], replacement, 1),
                encoding="utf-8")
    return True


def advance_threads(db: Database, manuscript: dict, open_comments: list,
                    service, docs_service,
                    bridge: DocBridge) -> list[dict]:
    """The verdict machine (docs/margin-threads-design.md): act on the
    latest unprocessed author reply of each open thread. Approve →
    cleanup (pending span becomes the new text); decline → revert (span
    becomes the old text); anything else is conversation and is left
    for chat. Every action replies a receipt and records state."""
    from . import threads as th

    actions: list[dict] = []
    if docs_service is None:
        return actions
    mid = manuscript["id"]
    by_id = {c["id"]: c for c in open_comments}
    for thread in th.open_threads(db, mid):
        comment = by_id.get(thread["origin_id"])
        if comment is None:
            continue
        verdict = None
        verdict_reply_id = None
        for reply in comment.get("replies", []):
            content = reply.get("content", "")
            if not content or th.is_ours(content):
                continue
            if (thread["last_author_reply_id"]
                    and reply.get("id") == thread["last_author_reply_id"]):
                verdict = None  # everything up to the watermark is old
                continue
            verdict = th.classify_reply(content)
            verdict_reply_id = reply.get("id")
        if verdict not in ("approve", "decline") \
                or thread["state"] != "proposed":
            continue
        replacement = (thread["proposed_new"] if verdict == "approve"
                       else thread["proposed_old"])
        ok = _replace_pending(db, manuscript, thread, replacement,
                              service, docs_service, bridge)
        if not ok:
            receipt = ("stale — the passage changed since this proposal; "
                       "re-proposing in chat")
            th.set_state(db, thread, "stale",
                         author_reply_id=verdict_reply_id)
            actions.append({"comment_id": thread["origin_id"],
                            "file": thread["file"], "action": "stale"})
        else:
            # The verdict WAS the author's decision: terminal verdicts
            # close their thread (the receipt is the resolving reply).
            # In-context review lives in the pending phase, where the
            # anchor survives; an orphaned open thread maps nothing.
            state = "cleaned" if verdict == "approve" else "declined"
            receipt = ("applied and closed — reopen or comment anew if "
                       "it reads wrong" if verdict == "approve"
                       else "reverted and closed")
            th.set_state(db, thread, state,
                         author_reply_id=verdict_reply_id)
            fresh = dict(th.get_thread(db, mid, thread["origin_id"]))
            meta_now = loads(fresh.get("metadata"), {}) or {}
            signal = ("declined" if verdict == "decline" else
                      "modified" if meta_now.get("original_new")
                      else "accepted")
            th.record_margin_verdict(db, mid, fresh, signal)
            action = {"comment_id": thread["origin_id"],
                      "file": thread["file"], "action": state}
            if signal == "modified":
                action["diff"] = (f"«{clamp(meta_now['original_new'])}» → "
                                  f"«{clamp(fresh['proposed_new'] or '')}»")
            actions.append(action)
        try:
            from .threads import PREFIX

            body = {"content": PREFIX + receipt}
            if actions[-1]["action"] in ("cleaned", "declined"):
                body["action"] = "resolve"
            reply = _execute(service.replies().create(
                fileId=_mapping(db, manuscript)[bridge.meta_key]["_master_id"],
                commentId=thread["origin_id"],
                body=body, fields="id",
            ))
            th.set_state(db, dict(th.get_thread(db, mid,
                                                thread["origin_id"])),
                         actions[-1]["action"], reply_id=reply.get("id"))
            if "action" in body:
                row = db.one(
                    "SELECT id FROM doc_comments WHERE manuscript_id = ? "
                    "AND comment_id = ?", (mid, thread["origin_id"]))
                if row:
                    db.update("doc_comments", row["id"],
                              {"state": "resolved"})
        except Exception:
            pass  # the text edit is the act; the receipt is a courtesy

    # Withdraw sweep: a PROPOSED thread whose comment vanished from the
    # open set means the author resolved it without approving — the
    # proposal is withdrawn: revert the pending span, record a bare
    # rejection-shaped closure (no re-asking in the margin).
    open_ids = {c["id"] for c in open_comments}
    for thread in th.open_threads(db, mid):
        if thread["state"] != "proposed" or thread["origin_id"] in open_ids:
            continue
        _replace_pending(db, manuscript, thread, thread["proposed_old"],
                         service, docs_service, bridge)
        th.set_state(db, thread, "withdrawn")
        th.record_margin_verdict(db, mid, thread, "withdrawn")
        actions.append({"comment_id": thread["origin_id"],
                        "file": thread["file"], "action": "withdrawn"})
    return actions


# ---------------------------------------------------- surgical diff push
# (margin-threads step 3: partial in means, total in result)

def _shift_requests(requests: list[dict], delta: int) -> list[dict]:
    """Rebase transplant requests (built against index 1) to an
    arbitrary insertion point."""
    def shift(obj):
        if isinstance(obj, dict):
            return {k: (v + delta if k in ("index", "startIndex", "endIndex")
                        and isinstance(v, int) else shift(v))
                    for k, v in obj.items()}
        if isinstance(obj, list):
            return [shift(x) for x in obj]
        return obj
    return shift(requests)


# The standard tab format, ratified 2026-08-10: the author picked the
# discernment tab's spacing as manuscript law. Body text only — headings
# keep the Doc's own heading spacing.
DOC_SPACING = {"line_spacing": 115, "space_above": 0, "space_below": 6}


def doc_spacing(manuscript: dict) -> dict:
    """[gdocs.spacing] in _exports/settings.toml overrides DOC_SPACING."""
    from .export import load_settings

    spacing = dict(DOC_SPACING)
    spacing.update((load_settings(manuscript).get("gdocs") or {})
                   .get("spacing") or {})
    # The manuscript's own publishing format (export setting
    # `publishing_format`) sets the whole tab (tab_format.py), its body
    # spacing included.
    name = str(load_settings(manuscript).get("publishing_format") or "").strip()
    if name:
        from . import publishing_format as pubfmt

        style = pubfmt.doc_tab_style(pubfmt.load(name))
        if style.get("line_spacing"):
            spacing["line_spacing"] = style["line_spacing"]
        if style.get("space_after") is not None:
            spacing["space_above"] = 0
            spacing["space_below"] = style["space_after"]
        spacing["format"] = style
    return spacing


def _spaced(style: dict, spacing: dict) -> bool:
    """True when a paragraph's own style already carries the standard
    spacing. Google leaves a zero magnitude out of a dimension, and an
    unset field (inherited from the named style) is not known to match,
    so it counts as unspaced: the safe side is a write."""
    def dim(key: str) -> float | None:
        value = style.get(key)
        if not isinstance(value, dict) or value.get("unit", "PT") != "PT":
            return None
        return float(value.get("magnitude", 0))

    line = style.get("lineSpacing")
    above, below = dim("spaceAbove"), dim("spaceBelow")
    return (line is not None and above is not None and below is not None
            and abs(float(line) - float(spacing["line_spacing"])) < 0.01
            and abs(above - float(spacing["space_above"])) < 0.01
            and abs(below - float(spacing["space_below"])) < 0.01)


def apply_tab_spacing(docs_service, master_id: str, tab_id: str,
                      spacing: dict, chain: dict | None = None) -> int:
    """Impose the standard paragraph spacing on a tab's NORMAL_TEXT
    paragraphs. Imported content arrives with Google's defaults (no
    space after paragraph), so every content write re-applies the
    standard. Only paragraphs that lack it are written: a tab already
    spaced takes no write at all, so its revision does not move (every
    resolve wrote the whole tab's spacing before, and with it voided
    every read made at the revision before). Returns the number of style
    requests sent."""
    doc = master_doc(docs_service, master_id)
    ranges: list[list[int]] = []

    def walk(tabs):
        for tab in tabs:
            if tab.get("tabProperties", {}).get("tabId") == tab_id:
                for item in tab.get("documentTab", {}).get("body", {}).get(
                        "content", []):
                    para = item.get("paragraph")
                    if not para:
                        continue
                    style = para.get("paragraphStyle", {})
                    named = style.get("namedStyleType", "NORMAL_TEXT")
                    if named != "NORMAL_TEXT" or _spaced(style, spacing):
                        continue
                    start = item.get("startIndex", 0)
                    end = item.get("endIndex", 0)
                    if not end or end <= start:
                        continue
                    if ranges and ranges[-1][1] == start:
                        ranges[-1][1] = end
                    else:
                        ranges.append([start, end])
            walk(tab.get("childTabs", []))

    walk(doc.get("tabs", []))
    requests = [{"updateParagraphStyle": {
        "range": {"tabId": tab_id, "startIndex": s, "endIndex": e},
        "paragraphStyle": {
            "lineSpacing": spacing["line_spacing"],
            "spaceAbove": {"magnitude": spacing["space_above"],
                           "unit": "PT"},
            "spaceBelow": {"magnitude": spacing["space_below"],
                           "unit": "PT"},
        },
        "fields": "lineSpacing,spaceAbove,spaceBelow"}}
        for s, e in ranges]
    if chain is not None and chain.get("rev") != doc.get("revisionId"):
        chain["rev"] = None  # someone else wrote since: the chain breaks
    if requests:
        body: dict = {"requests": requests}
        if chain and chain.get("rev"):
            body["writeControl"] = {"requiredRevisionId": chain["rev"]}
        reply = _execute(docs_service.documents().batchUpdate(
            documentId=master_id, body=body))
        if chain is not None:
            chain["rev"] = _written_revision(reply) if chain.get("rev") else None
    if spacing.get("format"):
        from . import tab_format

        return len(requests) + tab_format.apply(
            docs_service, master_id, tab_id, spacing["format"], chain)
    return len(requests)


def _written_revision(reply) -> str | None:
    """The revision id a batchUpdate left the Doc at, or None."""
    if not isinstance(reply, dict):
        return None
    return (reply.get("writeControl") or {}).get("requiredRevisionId")


def _cell_texts(table: dict) -> list[str]:
    """Every cell's text of a Docs table element, row-major."""
    return ["".join(e["textRun"].get("content", "")
                    for block in cell.get("content", [])
                    if "paragraph" in block
                    for e in block["paragraph"].get("elements", [])
                    if "textRun" in e).strip()
            for row in table.get("tableRows", [])
            for cell in row.get("tableCells", [])]


def _doc_paragraphs(docs_service, master_id: str,
                    tab_id: str, revision: dict | None = None) -> list[dict]:
    """Non-empty paragraphs of a tab with their doc index ranges:
    [{start, end, text}] in order. Rule paragraphs surface as '---' so
    they align positionally with the markdown export.

    A table surfaces as ONE unit {start, end, text, table: True, cells,
    lead_start, lead_blank}: the markdown export carries a table as one
    block, so the table element, not its cell paragraphs, is what aligns
    against it (it-cd0fb0ad59fb). `lead_start`/`lead_blank` describe the
    paragraph just before the table — Docs keeps one there always (it
    is where a new table's newline goes), and an edit must neither
    delete it while the table stands nor insert text at the table's own
    start index. `revision`, when given, receives the revision id of
    the read under "rev"."""
    doc = master_doc(docs_service, master_id)
    if revision is not None:
        revision["rev"] = doc.get("revisionId")
    out: list[dict] = []

    def walk(tabs):
        for tab in tabs:
            if tab.get("tabProperties", {}).get("tabId") == tab_id:
                prev = None
                for item in tab.get("documentTab", {}).get("body", {}).get(
                        "content", []):
                    last, prev = prev, item
                    table = item.get("table")
                    if table is not None:
                        lead_para = (last or {}).get("paragraph")
                        lead_text = "".join(
                            e.get("textRun", {}).get("content", "")
                            for e in (lead_para or {}).get("elements", []))
                        cells = _cell_texts(table)
                        out.append({
                            "start": item.get("startIndex", 0),
                            "end": item.get("endIndex", 0),
                            "text": "\n".join(cells), "cells": cells,
                            "table": True,
                            "lead_start": (last or {}).get("startIndex"),
                            "lead_blank": lead_para is not None
                            and not lead_text.strip()
                            and not any("horizontalRule" in e for e in
                                        lead_para.get("elements", []))})
                        continue
                    para = item.get("paragraph")
                    if not para:
                        continue
                    if any("horizontalRule" in e
                           for e in para.get("elements", [])):
                        out.append({"start": item.get("startIndex", 0),
                                    "end": item.get("endIndex", 0),
                                    "text": "---"})
                        continue
                    text = "".join(
                        e["textRun"].get("content", "")
                        for e in para.get("elements", [])
                        if "textRun" in e)
                    if text.strip():
                        out.append({"start": item.get("startIndex", 0),
                                    "end": item.get("endIndex", 0),
                                    "text": text})
            walk(tab.get("childTabs", []))
    walk(doc.get("tabs", []))
    return out


def _md_paragraphs(markdown: str) -> list[str]:
    return [p for p in re.split(r"\n\s*\n", markdown) if p.strip()]


_LIST_ITEM = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")


# A whole line that is one bracketed tag: `[Illustration: … ⇢ x.md]`,
# `[Omit: …]`, `[/Omit]`. A footnote definition (`[^X]: …`) does not end
# in `]`, and a link line ends in `)`.
_TAG_LINE = re.compile(r"^\s*\[(?!\^)[^\n]*\]\s*$")


def _md_units(markdown: str) -> list[str]:
    """`_md_paragraphs`, with a list block split into its items: the Doc
    holds one paragraph per bullet while the export joins consecutive
    items with single newlines, so the two sides would otherwise disagree
    on the paragraph count (Paper 1's Boundaries list, 2026-10-21).
    A block of stacked tag lines (no blank line between) splits the same
    way: Google's markdown import reads their soft breaks as spaces and
    lands them as one space-joined paragraph, so each tag is its own
    unit and goes in as its own paragraph (picture-story.md,
    2026-10-25)."""
    out: list[str] = []
    strip = is_strip_markdown(markdown)
    for block in _md_paragraphs(markdown):
        if strip and _LIST_ITEM.match(block):
            # A comic strip's list (`strip_line_breaks`): one Doc paragraph
            # per item, an item's continuation lines inside it.
            items: list[str] = []
            for line in block.split("\n"):
                if not line.strip():
                    continue
                if _LIST_ITEM.match(line) or not items:
                    items.append(line)
                else:
                    items[-1] += "\n" + line
            out.extend(items)
            continue
        # Blank lines are not lines here: the file's last block ends in
        # its trailing newline, and an empty last line kept a closing
        # list (a references list) whole (#427).
        lines = [l for l in block.split("\n") if l.strip()]
        if len(lines) > 1 and (all(_LIST_ITEM.match(l) for l in lines)
                               or all(_TAG_LINE.match(l) for l in lines)):
            out.extend(lines)
        else:
            out.append(block)
    return out


def _split_hard_breaks(export_paras: list[str],
                       doc_texts: list[str]) -> list[str]:
    """The export's paragraphs, with each hard-break join undone where
    the tab says it is a join. Google's export glues a paragraph that
    carries no space below onto the next one with a hard line break
    (measured 2026-10-25; also the illustration-tag-then-footnote case),
    which normalize_markdown may have turned into a backslash break or a
    bare newline, so the export can hold fewer paragraphs than the tab.
    A unit is split at its newlines only when every line matches the
    next Doc paragraph in turn; a real soft break inside one Doc
    paragraph keeps its unit whole, because its second line is not the
    next paragraph. A break marker is dropped from a piece only when the
    Doc paragraph does not itself end in that backslash."""
    out: list[str] = []
    j = 0
    for para in export_paras:
        lines = para.strip("\n").split("\n")
        if (len(lines) > 1 and j + len(lines) <= len(doc_texts)
                and all(_same_para(doc_texts[j + k].strip("\n"), line)
                        for k, line in enumerate(lines))):
            for k, line in enumerate(lines):
                piece = line.rstrip(" ")
                doc = doc_texts[j + k].rstrip("\n").rstrip()
                if (k < len(lines) - 1 and piece.endswith("\\")
                        and not doc.endswith("\\")):
                    piece = piece[:-1].rstrip(" ")
                out.append(piece)
            j += len(lines)
        else:
            out.append(para)
            j += 1
    return out


def _norm_para(text: str) -> str:
    """Word characters only, lowercased, list marker aside: a Doc list
    item's numbering is a glyph, not text, so the Docs API reads `foo`
    where the export reads `1. foo` (#427)."""
    return re.sub(r"\W+", "", _LIST_ITEM.sub("", text, count=1)).lower()


def _same_para(a: str, b: str, width: int = 40) -> bool:
    """Doc paragraph vs export paragraph, markup aside: their normalized
    texts (word characters only) agree on a common prefix."""
    na, nb = _norm_para(a), _norm_para(b)
    k = min(len(na), len(nb), width)
    return na[:k] == nb[:k] if k else na == nb


def first_divergence(doc_texts: list[str], export_paras: list[str]) -> dict:
    """Where the tab's paragraphs and the export's paragraphs part ways,
    aligned by normalized text. {index (0-based), doc, export,
    hard_break_after}: `hard_break_after` is the Doc paragraph the export
    joined to the next one with a hard line break (Google's export does
    this to an illustration tag followed directly by a footnote
    definition, with no empty paragraph between), else None."""
    doc = [t.strip("\n") for t in doc_texts]
    exp = [p.strip("\n") for p in export_paras]
    for i in range(min(len(doc), len(exp))):
        head, sep, tail = exp[i].partition("\n")
        if (sep and i + 1 < len(doc) and _same_para(doc[i], head)
                and _same_para(doc[i + 1], tail)):
            return {"index": i, "doc": doc[i], "export": exp[i],
                    "hard_break_after": doc[i]}
        if not _same_para(doc[i], exp[i]):
            return {"index": i, "doc": doc[i], "export": exp[i],
                    "hard_break_after": None}
    i = min(len(doc), len(exp))
    return {"index": i, "doc": doc[i] if i < len(doc) else "",
            "export": exp[i] if i < len(exp) else "",
            "hard_break_after": None}


def divergence_note(doc_texts: list[str], export_paras: list[str],
                    relpath: str, fix: bool = True) -> str:
    """The tail of diff_push's count-disagreement error: the first
    divergence, both sides clipped to 80 characters, and (with `fix`)
    the fix — left out when the push itself already wrote, since
    "nothing was written" would then be false."""
    d = first_divergence(doc_texts, export_paras)

    def clip(text: str) -> str:
        text = text.replace("\n", "\\n")
        return text if len(text) <= 80 else text[:79] + "…"

    note = (f"; first divergence at paragraph {d['index'] + 1}: "
            f"Doc «{clip(d['doc'])}» vs export «{clip(d['export'])}»")
    if not fix:
        return note
    if d["hard_break_after"] is not None:
        words = " ".join(d["hard_break_after"].split()[:6])
        return (note + ". Google's export joined two paragraphs with a hard "
                f"line break after «{words}» that the tab's paragraphs do "
                "not explain, even after authorlm re-applied the tab's "
                "paragraph spacing. Nothing was written. Settle any "
                f"margin threads, then authorlm doc push {relpath} "
                "--rebuild")
    return (note + ". Nothing was written. Settle any margin threads, "
            f"then authorlm doc push {relpath} --rebuild")


def _refuse_table_orphans(service, master_id: str, relpath: str,
                          tables: list[dict],
                          margin: "Margin | None" = None) -> None:
    """Stop a surgical push that would replace a table carrying open
    comment anchors (it-cd0fb0ad59fb). A comment counts when its quoted
    text sits inside the table's cells; an unreadable margin counts as
    bearing, because the safe path is the one that cannot destroy it."""
    flat = [flatten_whitespace(t.get("text", "")) for t in tables]
    try:
        comments = _open_comments(service, master_id, margin)
    except Exception:
        held, count = 1, "an unknown number of"
    else:
        held = 0
        for c in comments:
            quote = flatten_whitespace((c.get("quotedFileContent") or {}).get("value", ""))
            if quote and any(quote in f for f in flat):
                held += 1
        count = str(held)
    if held:
        raise LookupError(
            f"'{relpath}': this push changes a table that carries {count} "
            "open comment(s), and replacing the table would orphan them. "
            "Resolve or move the comments, or pass --rebuild to accept "
            "orphaning them.")


def _open_comment_anchors(db: Database, manuscript: dict, service,
                          master_id: str,
                          margin: "Margin | None" = None) -> list[dict]:
    """Every open margin comment as {comment_id, quoted, content}: the
    live Doc first (fetch_open_comments), the ingested doc_comments rows
    when the Doc cannot be read. Pull leaves ingested comments open in
    the Doc, so those rows are the last known open set; a stale row can
    only hold a paragraph a little longer, never orphan one."""
    try:
        live = _open_comments(service, master_id, margin)
    except Exception:
        return [{"comment_id": r["comment_id"], "quoted": r["quoted"] or "",
                 "content": r["content"] or ""}
                for r in db.all(
                    "SELECT comment_id, quoted, content FROM doc_comments "
                    "WHERE manuscript_id = ? AND state = 'ingested' "
                    "ORDER BY comment_created, comment_id",
                    (manuscript["id"],))]
    return [{"comment_id": c["id"],
             "quoted": (c.get("quotedFileContent") or {}).get("value", ""),
             "content": c.get("content", "")} for c in live]


def _anchored_paragraphs(texts: list[str],
                         comments: list[dict]) -> dict[int, list[dict]]:
    """Paragraph index → the open comments whose quoted anchor text lies
    in it, matched on flattened whitespace the way locate_quote matches.
    A quote that spans paragraphs marks each one it touches; a quote met
    more than once marks every occurrence (the Drive API gives the quote,
    not its position, and over-holding is the side that loses nothing).
    A quote found nowhere marks nothing."""
    # On the words alone, like locate_quote: a comment quotes rendered
    # text, so *religare* in the markdown is religare in the quote.
    spans, joined = [], ""
    for text in texts:
        start = len(joined)
        joined += _flat_prose(text)
        spans.append((start, len(joined)))
        joined += " "
    marks: dict[int, list[dict]] = {}
    for c in comments:
        needle = _flat_prose(c.get("quoted") or "")
        if not needle:
            continue
        at = joined.find(needle)
        while at >= 0:
            end = at + len(needle)
            for i, (s, e) in enumerate(spans):
                if s < end and e > at and c not in marks.get(i, []):
                    marks.setdefault(i, []).append(c)
            at = joined.find(needle, at + 1)
    return marks


def _hold_commented(canonical: list[str], local: list[str],
                    marks: dict[int, list[dict]]
                    ) -> tuple[list[str], list[dict]]:
    """The paragraphs this push may write, and the ones it holds back
    (it-e26a44f924be). The author: "Any particular paragraph that is
    being pushed in a targeted manner has a comment it should not be
    pushed until that comment is addressed." A changed (replaced or
    deleted) tab paragraph carrying an open comment keeps its OLD text
    in the target; every other change goes through. A one-for-one
    replace holds paragraph by paragraph; an uneven replace or a delete
    that touches a commented paragraph is held as a block, since its
    paragraphs do not pair. Insertions touch no existing anchor."""
    from difflib import SequenceMatcher

    if not marks:
        return list(local), []
    target: list[str] = []
    held: list[dict] = []

    def hold(i: int, new: str) -> None:
        held.append({"paragraph": canonical[i], "local": new,
                     "comments": [dict(c) for c in marks[i]]})

    for tag, i1, i2, j1, j2 in SequenceMatcher(
            None, canonical, local, autojunk=False).get_opcodes():
        if tag == "equal" or not any(i in marks for i in range(i1, i2)):
            target += local[j1:j2]
        elif tag == "replace" and i2 - i1 == j2 - j1:
            for k in range(i2 - i1):
                if i1 + k in marks:
                    target.append(canonical[i1 + k])
                    hold(i1 + k, local[j1 + k])
                else:
                    target.append(local[j1 + k])
        else:
            target += canonical[i1:i2]
            for i in range(i1, i2):
                if i in marks:
                    hold(i, "\n\n".join(local[j1:j2]))
    return target, held


_LIVE_FORM_STATES = ("written", "proposed", "conversation", "applied")


def _known_forms(db: Database, manuscript_id: str, relpath: str
                 ) -> list[dict]:
    """Every thread of this file that ever put a form in the tab, as
    {old, new, live, comment}: `live` while its form is still owed a
    verdict, `comment` the margin comment it answers (author comments)."""
    out = []
    for r in db.all(
            "SELECT origin_type, origin_id, state, proposed_old, "
            "proposed_new FROM doc_threads WHERE manuscript_id = ? "
            "AND file = ? ORDER BY created_at, id", (manuscript_id, relpath)):
        out.append({
            "old": _form_flat(r["proposed_old"] or ""),
            "new": _form_flat(r["proposed_new"] or ""),
            "live": r["state"] in _LIVE_FORM_STATES,
            "comment": (r["origin_id"] if r["origin_type"] == "author_comment"
                        else None)})
    return out


def _form_flat(text: str) -> str:
    """Text as a form's halves read in the export: no strike, emphasis
    or escapes, whitespace collapsed."""
    return flatten_whitespace(re.sub(r"[*_~\\]", "", rendered_text(text)))


def _form_owner(paragraph: str, known: list[dict]) -> dict | None:
    """The thread whose form is in this export paragraph: a live one
    first (a paragraph with a live form is never overwritten), else the
    newest settled one, else None (markers nobody recorded, which still
    block: they may be the author's own).

    Match on the form halves `pending_forms` reads, not a bare substring
    of the paragraph: a settled thread whose new half was "." (or any
    short common token) otherwise owned every marked paragraph that
    merely contained that token, and diff_push cleared a live or
    hand-written form as an "orphan" (2026-10-31, discernment.md)."""
    owners: list[dict] = []
    seen: set[int] = set()
    for form in form_grammar.pending_forms(paragraph):
        fo, fn = _form_flat(form["old"]), _form_flat(form["new"])
        for i, k in enumerate(known):
            if i in seen:
                continue
            # Replace: the old half is what the record planted and the
            # author does not edit; a rewritten green half still owns.
            # Insert: only the new half exists — exact match, or the
            # push blocks (None) rather than clearing a rewritten live
            # form under a short settled token.
            if fo and fo == k["old"]:
                owners.append(k)
                seen.add(i)
            elif not fo and not k["old"] and fn and fn == k["new"]:
                owners.append(k)
                seen.add(i)
    live = [k for k in owners if k["live"]]
    if live:
        return live[0]
    return owners[-1] if owners else None


def diff_push(db: Database, manuscript: dict, relpath: str,
              service, docs_service,
              bridge: DocBridge | None = None,
              clearing: tuple[str, ...] = (),
              seen: dict | None = None,
              margin: "Margin | None" = None) -> dict:
    """Push local changes into a tab by editing only the changed
    paragraphs — anchors (margin threads, ingested comments) on
    untouched text survive by construction. Diffs in EXPORT space (both
    sides normalized markdown), maps paragraphs positionally onto the
    tab's structure, imports replacement paragraphs through the
    temp-doc pipeline so Google owns md→rich conversion, and PROVES the
    result by read-back equivalence (one retry, then a loud conflict —
    never a silent rebuild). Bails to a conflict whenever an edit
    overlaps a pending thread span.

    A changed paragraph carrying an open margin comment is HELD at its
    old tab text (it-e26a44f924be) and returned under "held" with its
    comments; the rest of the change lands. The local file keeps its new
    text. `pushed_hash` then records what the tab actually holds, so the
    next pull reads the file as local_ahead (only local moved off the
    base), never a conflict, and never overwrites the held text; the
    next push after the comment is resolved lands it.

    `margin` is the verb's one read of the open comments (`Margin`);
    without one, this push makes its own, read once for all its checks.

    `seen` is the push guard's read, {tab, revision}: the first pass
    uses its tab text instead of exporting the whole Doc again, provided
    the Doc's revision has not moved since; when it has, the tab is read
    afresh instead. Every write names the
    revision it was planned against (Google declines it if the Doc moved
    in between), and a push whose writes and read-back form one unbroken
    chain records the revision it left as this tab's `doc_rev`; the next
    guarded push skips its export while the Doc still stands there."""
    import hashlib as _hashlib

    from googleapiclient.errors import HttpError

    from difflib import SequenceMatcher

    from googleapiclient.http import MediaInMemoryUpload

    from .revisions import strip_embed_lines as _strip_embeds

    bridge = bridge or manuscript_bridge(manuscript)
    mid = manuscript["id"]
    meta = _mapping(db, manuscript)
    links = meta.get(bridge.meta_key, {})
    master_id = links.get("_master_id")
    entry = links.get(relpath) or {}
    tab_id = entry.get("tab_id")
    if not (master_id and tab_id):
        raise LookupError(f"'{relpath}' has no tab in the master Doc")
    if margin is None or margin.doc_id != master_id:
        margin = Margin(service, master_id)
    # AFTER the no-tab refusal, deliberately: this reads the file, and a
    # mapped-but-missing file would otherwise surface a raw
    # FileNotFoundError in place of the precise message above.
    _refuse_mid_rewrite(
        relpath, (bridge.root / relpath).read_text(encoding="utf-8"))

    local_md = _strip_embeds(normalize_markdown(
        (bridge.root / relpath).read_text(encoding="utf-8")))

    # Same boundary set and positional order pull_doc/reconcile use — every
    # live tab title, not just mapped essay files, is a split boundary; a
    # tab that follows this one in the export but isn't recognized would
    # have its heading and body swallowed into this section instead
    # (it-x7-2, diff_push parity). docs_service is required here (already
    # used unconditionally below for paragraph reads and batchUpdate), so
    # this is not best-effort the way pull_doc/reconcile's is.
    def tab_markdown() -> str:
        text = fetch_tab_markdown(service, docs_service, master_id, links,
                                  bridge, relpath, db)
        return text if text is not None else normalize_markdown("")

    # revs["now"]: the revision of the last paragraph read, which every
    # write requires. revs["sure"]: that same revision when the tab text
    # was read at it too (else None), the one a doc_rev may record.
    revs: dict = {"now": None, "sure": None}

    def read_tab(reuse: dict | None = None
                 ) -> tuple[str, list[dict], list[str]]:
        """The tab's export and its Doc paragraphs, aligned: hard-break
        joins the Doc's own paragraphs explain are split back apart.
        `reuse` is the guard's read, used in place of an export while the
        Doc still stands at its revision. The revision is Doc-wide, so an
        edit to any tab makes it stale: then it is simply not reused,
        and the tab is read afresh (#417)."""
        if reuse is not None:
            before, md = reuse.get("revision"), reuse["tab"]
        else:
            before = doc_revision(docs_service, master_id)
            md = tab_markdown()
        got: dict = {}
        paras = _doc_paragraphs(docs_service, master_id, tab_id, got)
        revs["now"] = got.get("rev")
        revs["sure"] = (revs["now"] if before and before == revs["now"]
                        else None)
        if reuse is not None and revs["sure"] is None:
            return read_tab()
        return md, paras, _split_hard_breaks(
            _md_units(md), [d["text"] for d in paras])

    def read_tab_healed(healed: bool, reuse: dict | None = None
                        ) -> tuple[str, list[dict], list[str], bool]:
        """`read_tab`, after re-applying spacing once when the Doc's
        paragraphs and the export's disagree in number. Spacing is style
        only, the standard every content write imposes."""
        md, paras, units = read_tab(reuse)
        if len(paras) != len(units) and not healed:
            # A tab left without paragraph spacing (an earlier push that
            # failed before spacing was applied, or a hand edit) exports
            # joined paragraphs no alignment can always undo.
            apply_tab_spacing(docs_service, master_id, tab_id,
                              doc_spacing(manuscript))
            healed = True
            md, paras, units = read_tab()
        return md, paras, units, healed

    # Edits this push has already sent: a disagreement found after a
    # write is not "nothing was written" (ported from PR #236).
    sent = 0

    def disagreement(paras: list[dict], units: list[str]) -> LookupError:
        head = (f"diff push: tab structure and export disagree "
                f"({len(paras)} vs {len(units)} paragraphs)")
        if sent:
            note = divergence_note([d["text"] for d in paras], units,
                                   relpath, fix=False)
            return LookupError(
                head + note + f". This push wrote {sent} edit(s) to "
                f"{relpath}'s tab before its read-back failed, so the tab "
                f"may hold part of it: see authorlm doc diff {relpath}, "
                "then settle any margin threads and retry, or use a "
                "rebuild push. This is a bridge bug to file, not a Doc "
                "to fix by hand")
        return LookupError(
            head + divergence_note([d["text"] for d in paras], units,
                                   relpath))

    healed = False

    # Forms whose verdict is already in the record (cleaned/declined) but
    # which still stand in the tab are not pending threads: take them out
    # in place first, so the paragraph diff below neither stops on their
    # markers nor miscounts the tab's paragraphs (it-459f2c04ef77). The
    # base is left for this push to record.
    settled = settled_form_outcomes(db, mid, relpath)
    news = form_news(db, mid, relpath)
    if settled or news:
        # Validation precedes every text write, this one included: a tab
        # whose structure the export does not explain is left untouched.
        _md0, paras0, units0, healed = read_tab_healed(healed)
        if len(paras0) != len(units0):
            raise disagreement(paras0, units0)
        faults = settle_forms_in_tab(
            db, manuscript, relpath, settled, docs_service, bridge=bridge,
            record_base=False, remnants=news)
        if faults:
            raise LookupError(
                f"diff push: settled forms could not be taken out of "
                f"{relpath}'s tab in place ({'; '.join(faults)})")

    # The guard's read stands only while nothing has written since it:
    # settling forms above wrote to the tab.
    reuse = seen if seen and seen.get("revision") and not (
        settled or news) else None

    def vouch(rev: str | None, base: str) -> None:
        """Record that the tab holds `base`, its pushed base, at `rev`."""
        if rev:
            _keep_pushed(db, manuscript, base)
            entry["doc_rev"] = rev
        else:
            entry.pop("doc_rev", None)

    anchors: list[dict] | None = None
    forms_known = _known_forms(db, mid, relpath)
    orphan_holds: dict[int, str] = {}

    def open_ids() -> set[str]:
        nonlocal anchors
        if anchors is None:
            anchors = _open_comment_anchors(db, manuscript, service,
                                            master_id, margin)
        return {c["comment_id"] for c in anchors}

    strip_file = is_strip_markdown(local_md)
    for attempt in (1, 2):
        orphan_holds.clear()
        tab_md, doc_paras, tab_paras, healed = read_tab_healed(
            healed, reuse if attempt == 1 else None)
        canonical = [form_grammar.strip_pending(p)[0].strip("\n")
                     for p in tab_paras]
        local_paras = [p.strip("\n") for p in _md_units(local_md)]
        if canonical == local_paras:
            # Same canonical bytes as push_doc / three_way / reconcile
            # (normalize_markdown's trailing newline). Hashing the
            # join(paras) form made only-local edits look like both
            # sides moved → false CONFLICT → --force data loss.
            entry["pushed_hash"] = _hashlib.sha256(
                local_md.encode()).hexdigest()[:16]
            entry["checked_out"] = True
            vouch(revs["sure"], local_md)
            links[relpath] = entry
            _save_mapping(db, manuscript, meta)
            return {"relpath": relpath, "mode": "diff", "ops": 0}

        if len(doc_paras) != len(tab_paras):
            raise disagreement(doc_paras, tab_paras)

        # Replaces use <<old>>{{new}}; critique insertions are {{new}}
        # alone — both block any overlapping surgical edit, whole push,
        # BEFORE the comment hold below: a pending form is settled first,
        # never quietly held.
        for tag, i1, i2, j1, j2 in SequenceMatcher(
                None, canonical, local_paras, autojunk=False).get_opcodes():
            # `clearing` names withdrawn forms' keys (a supersede): a
            # paragraph whose markers belong only to them may be
            # overwritten with the local text, which never held them.
            if tag == "equal":
                continue
            # A form no live thread owns (its thread went stale, was
            # approved or declined, while its markers stayed in the tab)
            # does not block the push: the local file never held it, so
            # the paragraph takes the local text (2026-10-30: the only way
            # out was hand surgery or a rebuild, which orphans comments).
            # One whose thread's own comment is still open is held, with
            # that comment, rather than written over its anchor.
            blocked = False
            for i in range(i1, i2):
                if not ("<<" in tab_paras[i] or "{{" in tab_paras[i]):
                    continue
                if clearing and any(k in tab_paras[i] for k in clearing):
                    continue
                owner = _form_owner(tab_paras[i], forms_known)
                if owner is None or owner["live"]:
                    blocked = True
                    break
                if owner["comment"] and owner["comment"] in open_ids():
                    orphan_holds.setdefault(i, owner["comment"])
            if blocked:
                raise LookupError(
                    "diff push: the edit overlaps a pending margin "
                    "thread — settle the thread first "
                    f"[{tag} {i1}:{i2} tab={tab_paras[i1:i2]!r} "
                    f"local={local_paras[j1:j2]!r}]")

        # Hold every changed paragraph an open comment is anchored in
        # (it-e26a44f924be); `target` is what this push writes.
        if anchors is None:
            anchors = _open_comment_anchors(db, manuscript, service,
                                            master_id, margin)
        marks = _anchored_paragraphs([d["text"] for d in doc_paras], anchors)
        for i, cid in orphan_holds.items():
            hit = next((c for c in anchors if c["comment_id"] == cid), None)
            if hit is not None and hit not in marks.get(i, []):
                marks.setdefault(i, []).append(hit)
        target, held = _hold_commented(canonical, local_paras, marks)
        if held and target == canonical:
            entry["pushed_hash"] = _hashlib.sha256(form_grammar.strip_pending(
                tab_md)[0].encode()).hexdigest()[:16]
            entry["checked_out"] = True
            vouch(revs["sure"], form_grammar.strip_pending(tab_md)[0])
            links[relpath] = entry
            _save_mapping(db, manuscript, meta)
            return {"relpath": relpath, "mode": "diff", "ops": 0,
                    "held": held}

        requests: list[dict] = []
        opcodes = SequenceMatcher(None, canonical, target,
                                  autojunk=False).get_opcodes()
        ops = 0
        for tag, i1, i2, j1, j2 in reversed(opcodes):
            if tag == "equal":
                continue
            ops += 1
            # A table is one unit here (it-cd0fb0ad59fb): a changed table
            # is replaced whole, so every comment anchored inside it would
            # go with it. The author's rule is that no comment on a tab is
            # lost, so a table edit that would take one stops, named.
            doomed = ([d for d in doc_paras[i1:i2] if d.get("table")]
                      if tag in ("replace", "delete") else [])
            if doomed:
                _refuse_table_orphans(service, master_id, relpath, doomed,
                                      margin)
            start = None
            if tag in ("replace", "delete") and i2 > i1:
                start = doc_paras[i1]["start"]
                end = doc_paras[i2 - 1]["end"]
                first = doc_paras[i1]
                if first.get("table") and first.get("lead_blank"):
                    # The empty paragraph Docs keeps before a table goes
                    # with it; a replacing insertTable makes a fresh one.
                    start = first["lead_start"]
                if i2 == len(doc_paras):
                    if not doc_paras[-1].get("table"):
                        end -= 1  # the tab's final newline is not deletable
                elif (doc_paras[i2].get("table")
                      and end == doc_paras[i2]["start"]):
                    end -= 1  # the newline before a kept table must stay
                requests.append({"deleteContentRange": {"range": {
                    "tabId": tab_id, "startIndex": start,
                    "endIndex": end}}})
            if tag in ("replace", "insert") and j2 > j1:
                chunk = "\n\n".join(target[j1:j2]) + "\n"
                if strip_file:
                    chunk = strip_line_breaks(chunk, strip=True)
                chunk = escape_math(escape_footnotes(chunk))
                media = MediaInMemoryUpload(chunk.encode("utf-8"),
                                            mimetype=MARKDOWN_MIME)
                temp = _execute(service.files().create(
                    body={"name": f"authorlm-diff-{Path(relpath).stem}",
                          "mimeType": GDOC_MIME},
                    media_body=media, fields="id",
                ))
                try:
                    temp_doc = _execute(docs_service.documents().get(
                        documentId=temp["id"]))
                finally:
                    _execute(service.files().delete(fileId=temp["id"]))
                if not doc_paras:
                    # Empty tab: nothing to insert before or after, so
                    # the block lands at the body's start (index 1),
                    # ahead of the tab's lone trailing newline
                    # (it-06cb8c2057c3).
                    requests.append(_shift_requests(
                        transplant_requests(temp_doc, tab_id), 0))
                elif start is not None or (
                        i1 < len(doc_paras)
                        and not doc_paras[i1].get("table")):
                    # Insert BEFORE an existing paragraph (or where the
                    # replaced span began): imported paragraphs each end
                    # with a newline, so the block closes cleanly
                    # against what follows.
                    position = (start if start is not None
                                else doc_paras[i1]["start"])
                    requests.append(_shift_requests(
                        transplant_requests(temp_doc, tab_id),
                        position - 1))
                elif i1 < len(doc_paras) and doc_paras[i1]["lead_blank"]:
                    # Before a kept table: a table's start index is not
                    # inside any paragraph, so the block goes into the
                    # empty paragraph Docs keeps ahead of it.
                    position = doc_paras[i1]["lead_start"]
                    requests.append(_shift_requests(
                        transplant_requests(temp_doc, tab_id),
                        position - 1))
                elif i1 < len(doc_paras):
                    # Before a kept table whose lead paragraph has text
                    # (that paragraph is doc_paras[i1 - 1]): open a fresh
                    # paragraph after it, as the append below does.
                    if i1 == 0:
                        raise LookupError(
                            "diff push: no paragraph stands before the "
                            "tab's opening table to insert into")
                    position = doc_paras[i1 - 1]["end"] - 1
                    requests.append([{"insertText": {
                        "location": {"tabId": tab_id, "index": position},
                        "text": "\n"}}])
                    requests.append(_shift_requests(
                        transplant_requests(temp_doc, tab_id), position))
                elif doc_paras[-1].get("table"):
                    # Append after a closing table: the paragraph Docs
                    # keeps after every table is empty here (else it
                    # would be the last unit), so the block lands in it.
                    position = doc_paras[-1]["end"]
                    requests.append(_shift_requests(
                        transplant_requests(temp_doc, tab_id),
                        position - 1))
                else:
                    # Append at tab end: open a fresh paragraph first —
                    # inserting at end-1 lands INSIDE the last
                    # paragraph, before its trailing newline.
                    position = doc_paras[-1]["end"] - 1
                    requests.append([{"insertText": {
                        "location": {"tabId": tab_id, "index": position},
                        "text": "\n"}}])
                    requests.append(_shift_requests(
                        transplant_requests(temp_doc, tab_id), position))

        flat: list[dict] = []
        for r in requests:
            flat.extend(r if isinstance(r, list) else [r])
        planned = revs["now"]
        chain: dict = {"rev": planned}
        if flat:
            body: dict = {"requests": flat}
            if planned:
                body["writeControl"] = {"requiredRevisionId": planned}
            try:
                reply = _execute(docs_service.documents().batchUpdate(
                    documentId=master_id, body=body))
            except HttpError as err:
                if planned and "revision" in str(err).lower():
                    raise DocChanged(f"{relpath}: the Doc changed during "
                                     "the push. push again") from err
                raise
            chain["rev"] = _written_revision(reply) if planned else None
            sent += ops
            # Spacing BEFORE the read-back: inserted paragraphs carry none,
            # and Google's export joins unspaced paragraphs with hard line
            # breaks, so a read-back taken first saw fewer paragraphs than
            # the tab held and failed every push that inserted one
            # (2026-10-25, read-again.md).
            apply_tab_spacing(docs_service, master_id, tab_id,
                              doc_spacing(manuscript), chain=chain)

        verify_md, _verify_doc, verify_paras = read_tab()
        verify = [form_grammar.strip_pending(p)[0].strip("\n")
                  for p in verify_paras]
        if verify == target:
            # A partial push records what the tab now holds, not the
            # local file: pull then sees only local moved (local_ahead)
            # and keeps the held paragraphs' new text.
            pushed = (form_grammar.strip_pending(verify_md)[0] if held
                      else local_md)
            entry["pushed_hash"] = _hashlib.sha256(
                pushed.encode()).hexdigest()[:16]
            entry["checked_out"] = True
            # Only this tab was written, so every other tab vouched for at
            # the revision the writes started from still holds its base
            # at the revision they ended on, if nobody wrote in between.
            unbroken = bool(planned and chain["rev"]
                            and revs["sure"] == chain["rev"])
            if unbroken:
                for other, value in links.items():
                    if (other != relpath and isinstance(value, dict)
                            and value.get("doc_rev") == planned):
                        value["doc_rev"] = chain["rev"]
            vouch(chain["rev"] if unbroken else None, pushed)
            links[relpath] = entry
            _save_mapping(db, manuscript, meta)
            out = {"relpath": relpath, "mode": "diff", "ops": ops}
            if held:
                out["held"] = held
            return out
        if attempt == 2:
            raise LookupError(
                "diff push: read-back verification failed twice — the "
                "tab and local disagree; resolve by pull or an explicit "
                "rebuild push")
    raise LookupError("diff push: unreachable")


def decide_thread(db: Database, manuscript: dict, comment_id: str,
                  verdict: str, reason: str | None = None,
                  service=None, docs_service=None, llm=None,
                  bridge: DocBridge | None = None) -> dict:
    """Chat stays sovereign: decide a proposed thread from outside the
    margin. Same text operations, same receipts, same evidence — and the
    one path where an EXPLAINED verdict is natural, so the reason (the
    author's words verbatim) feeds the scoped distiller."""
    from . import threads as th
    from .styles import guide_chain as _guide_chain

    if verdict not in ("approve", "decline"):
        raise ValueError("verdict must be approve or decline")
    bridge = bridge or manuscript_bridge(manuscript)
    mid = manuscript["id"]
    thread = th.get_thread(db, mid, comment_id)
    if thread is None:
        raise LookupError(f"no thread for comment '{comment_id}'")
    thread = dict(thread)
    if thread["state"] != "proposed":
        raise ValueError(f"thread is {thread['state']}, not proposed")
    replacement = (thread["proposed_new"] if verdict == "approve"
                   else thread["proposed_old"])
    if not _replace_pending(db, manuscript, thread, replacement,
                            service, docs_service, bridge):
        th.set_state(db, thread, "stale")
        raise LookupError("the passage changed since this proposal — "
                          "it is now stale; re-propose against current text")
    state = "cleaned" if verdict == "approve" else "declined"
    th.set_state(db, thread, state)
    fresh = dict(th.get_thread(db, mid, comment_id))
    signal = ("declined" if verdict == "decline" else
              "modified" if (loads(fresh.get("metadata"), {}) or {})
              .get("original_new") else "accepted")
    th.record_margin_verdict(
        db, mid, fresh, signal, explanation=reason, llm=llm,
        guide_chain=_guide_chain(db, mid, thread["file"]))
    receipt = ("applied and closed (decided in chat)"
               if verdict == "approve"
               else "reverted and closed (decided in chat)")
    if reason:
        receipt += f" — {reason}"
    try:
        _execute(service.replies().create(
            fileId=_mapping(db, manuscript)[bridge.meta_key]["_master_id"],
            commentId=comment_id,
            body={"content": th.PREFIX + receipt, "action": "resolve"},
            fields="id",
        ))
        row = db.one(
            "SELECT id FROM doc_comments WHERE manuscript_id = ? "
            "AND comment_id = ?", (mid, comment_id))
        if row:
            db.update("doc_comments", row["id"], {"state": "resolved"})
    except Exception:
        pass
    return {"comment_id": comment_id, "state": state, "signal": signal}


def _write_resolved_text(path: Path, root: Path, final: str) -> str:
    """Write a resolve's final text back to disk WITH its illustration
    embed lines. The Doc never carries embed lines (push strips them),
    so the text a filter, lens, or critique resolve reads back from a
    tab is embed-free — and writing it as-is silently unlinked every
    rendered illustration in the essay (the tag stayed, the picture
    under it vanished from Obsidian; 15 slots across SMSTTD). The ordinary pull re-inserts them; this is the same
    step, the prior pick winning while its file exists."""
    prior = path.read_text(encoding="utf-8") if path.exists() else ""
    normalized = normalize_markdown(final)
    normalized = reembed(normalized, root, capture_embeds(prior))
    path.write_text(normalized if normalized.endswith("\n")
                    else normalized + "\n", encoding="utf-8")
    return normalized
