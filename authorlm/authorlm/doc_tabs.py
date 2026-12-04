"""A Google Doc export with one tab per file (`export docx --upload --as-doc`).

Google imports a .docx as one tab, and an import over a Doc with tabs
replaces them all with one. So the export's Doc build is imported once into
a throwaway Doc, with a marker paragraph before each file
(`export.PAGE_MARK`), and each file's part of it is written into a tab of
the reader's Doc through the Docs API: text, every paragraph and character
style, footnotes, pictures, lists and tables. Writing into tabs is also
what keeps the Doc's id, link and sharing on a re-export.

The API cannot duplicate a tab, insert a page-number field, or draw behind
the text, so the two page marks of a watermarked copy come from a *template
Doc*: blank tabs whose footer holds a page number and whose header holds a
picture behind the text, duplicated by hand once (`export doc-template`).
Drive's files.copy keeps them; the footer words and the picture are then
replaced with this reader's. Without a template, or with more files than it
has tabs, a tab gets the watermark words in its footer and nothing else,
and `Written.no_number` and `Written.no_diagonal` name it. An existing Doc keeps the marks its tabs have.

What the API has no request for is written as near as it goes and counted
in `Written.lost`: an equation as its TeX, an internal link as plain text.
A picture's alt text is never kept (no request sets one). A rule is drawn
as a paragraph border.

Terms: a *page* is one file of the export (`export.DocPage`), written to
one tab; a *mark* is the footer line or the diagonal picture.
"""
from __future__ import annotations

import re
import subprocess
import tempfile
import zipfile
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from . import docx_style
from .export import PAGE_MARK, DocPage
from .gdocs import _execute, _utf16_len
from .normalize import DISPLAY_MATH, INLINE_MATH

MAX_DEPTH = 2            # Google nests tabs three deep: levels 0, 1 and 2
PLACEHOLDER = "AUTHORLM WATERMARK"   # the template's footer words
DRAWING = ""       # how the API shows a Word drawing it cannot expose
_PRIVATE = re.compile("[-]")   # insertText drops these silently

TEXT_FIELDS = ("bold", "italic", "underline", "strikethrough", "smallCaps",
               "backgroundColor", "foregroundColor", "fontSize",
               "weightedFontFamily", "baselineOffset", "link")
BORDERS = ("borderBetween", "borderTop", "borderBottom", "borderLeft",
           "borderRight")
PARA_FIELDS = ("namedStyleType", "alignment", "lineSpacing", "direction",
               "spacingMode", "spaceAbove", "spaceBelow", *BORDERS,
               "indentFirstLine", "indentStart", "indentEnd",
               "keepLinesTogether", "keepWithNext", "avoidWidowAndOrphan",
               "shading")
CELL_FIELDS = ("backgroundColor", "borderLeft", "borderRight", "borderTop",
               "borderBottom", "paddingLeft", "paddingRight", "paddingTop",
               "paddingBottom", "contentAlignment")
PAGE_STYLE = ("pageSize", "marginTop", "marginBottom", "marginLeft",
              "marginRight")
_RULE = {"color": {"color": {"rgbColor": {"red": .6, "green": .6, "blue": .6}}},
         "width": {"magnitude": 1, "unit": "PT"},
         "padding": {"magnitude": 1, "unit": "PT"}, "dashStyle": "SOLID"}


@dataclass(frozen=True, slots=True)
class Written:
    """What a write left in the Doc, read back from it."""
    tabs: tuple[tuple[int, str], ...]      # (depth, title), in order
    tab_ids: dict[str, str]                # page name → tab id
    lost: dict[str, int]                   # what could not be kept → count
    no_number: tuple[str, ...]             # tabs whose footer has no page number
    no_diagonal: tuple[str, ...]           # tabs without the diagonal mark


# ------------------------------------------------------------ the tab tree

def flat_tabs(doc: dict) -> list[dict]:
    """[{id, parent, title, depth, body}] for every tab, reading order."""
    out: list[dict] = []

    def walk(tabs: list | None, parent: str | None, depth: int) -> None:
        for tab in tabs or []:
            props = tab.get("tabProperties", {})
            out.append({"id": props.get("tabId"), "parent": parent,
                        "title": props.get("title", ""), "depth": depth,
                        "body": tab.get("documentTab", {})})
            walk(tab.get("childTabs"), props.get("tabId"), depth + 1)

    walk(doc.get("tabs"), None, 0)
    return out


def tab_tree(pages: list[DocPage]) -> list[tuple[str, str | None, int]]:
    """(page name, parent page, depth) in order, never deeper than Google
    nests: a deeper page becomes a sibling of its parent."""
    depth: dict[str, int] = {}
    above: dict[str, str | None] = {}
    out: list[tuple[str, str | None, int]] = []
    for page in pages:
        parent = page.parent
        while parent is not None and depth[parent] >= MAX_DEPTH:
            parent = above[parent]
        above[page.name] = parent
        depth[page.name] = 0 if parent is None else depth[parent] + 1
        out.append((page.name, parent, depth[page.name]))
    return out


def assign_tabs(tabs: list[dict], pages: list[DocPage],
                remembered: dict[str, str]) -> dict[str, str | None]:
    """Which existing tab each page is written to: the one it had last
    time, else the one with its title, else any left over (those that
    carry page marks first), else None: a tab to add."""
    free = {tab["id"]: tab for tab in tabs}
    found: dict[str, str | None] = {}
    for page in pages:
        if remembered.get(page.name) in free:
            found[page.name] = remembered[page.name]
            del free[remembered[page.name]]
    for page in pages:
        if page.name in found:
            continue
        same = next((i for i, t in free.items() if t["title"] == page.title), None)
        if same:
            found[page.name] = same
            del free[same]
    spare = sorted(free, key=lambda i: not _footer_text(free[i]["body"]))
    for page in pages:
        if page.name not in found:
            found[page.name] = spare.pop(0) if spare else None
    return found


def arrange_requests(tabs: list[dict], pages: list[DocPage],
                     ids: dict[str, str]) -> list[dict]:
    """Title, order and nest the pages' tabs, then delete every other tab.
    Tabs go to the root first: deleting a tab deletes its children, and a
    move never has to pass through an older nesting."""
    tree = tab_tree(pages)
    title = {page.name: page.title for page in pages}
    want = [(ids[n], ids[p] if p else None, title[n]) for n, p, _ in tree]
    if [(t["id"], t["parent"], t["title"]) for t in tabs] == want:
        return []

    def props(fields: str, **values) -> dict:
        return {"updateDocumentTabProperties": {
            "tabProperties": values, "fields": fields}}

    out = [props("parentTabId,index", tabId=t["id"], index=0)
           for t in sorted(tabs, key=lambda t: -t["depth"]) if t["parent"]]
    placed: Counter = Counter()
    for tab_id, parent, name in want:
        out.append(props("title,parentTabId,index", tabId=tab_id, title=name,
                         index=placed[parent],
                         **({"parentTabId": parent} if parent else {})))
        placed[parent] += 1
    keep = {tab_id for tab_id, _, _ in want}
    out += [{"deleteTab": {"tabId": t["id"]}} for t in tabs
            if t["id"] not in keep]
    return out


# ----------------------------------------------------- one segment's content

class Segment:
    """The requests that write imported content into one segment (a tab's
    body, or one footnote) of another Doc. Indexes are computed as the
    requests will find them: text first, then styles over the finished
    text, then list markers from the end backwards, since a marker request
    eats the tab characters that carry its nesting."""

    def __init__(self, source: dict, tab_id: str, segment_id: str = "",
                 maths: list[str] | None = None):
        self.source = source
        self.where = {"tabId": tab_id}
        if segment_id:
            self.where["segmentId"] = segment_id
        self.in_body = not segment_id
        self.maths = maths if maths is not None else []
        self.lost: Counter = Counter()
        self.expect: list[str] = []          # each non-empty paragraph's text
        self.footnotes: list[tuple[int, str]] = []   # (request number, note id)
        self._inserts: list[dict] = []
        self._tables: list[dict] = []
        self._paras: list[tuple[int, int, dict, bool]] = []
        self._texts: list[tuple[int, int, dict]] = []
        self._lists: list[tuple[int, list[dict]]] = []
        self._break_next = False
        self._chapters = 0       # level-1 headings written so far

    def _range(self, start: int, end: int) -> dict:
        return {**self.where, "startIndex": start, "endIndex": end}

    def _insert_text(self, at: int, text: str) -> int:
        if text:
            self._inserts.append({"insertText": {
                "location": {**self.where, "index": at}, "text": text}})
        return at + _utf16_len(text)

    def write(self, content: list[dict], at: int, in_table: bool = False) -> int:
        """Write `content` at index `at`, which must stand at the start of
        an empty paragraph: that paragraph's own newline ends the last
        one written. Returns the index of that newline."""
        items = [c for c in content if "paragraph" in c or "table" in c]
        lines: list[dict] = []
        for i, item in enumerate(items):
            if "table" in item:
                at = self._table(item["table"], at)
                continue
            first = self.in_body and not in_table and i == 0 and at == 1
            line = self._paragraph(item["paragraph"], at, first, in_table)
            lines.append(line)
            at = line["end"]
            # insertTable brings the newline that ends the paragraph before.
            if i + 1 < len(items) and "table" not in items[i + 1]:
                at = self._insert_text(at, "\n")
        self._group_lists(lines)
        return at

    def _paragraph(self, para: dict, at: int, first: bool,
                   in_table: bool) -> dict:
        start, shown = at, ""
        style = dict(para.get("paragraphStyle", {}))
        bullet = para.get("bullet")
        if bullet and not self._marked(bullet):
            # An item's next paragraph: pandoc gives it an empty marker,
            # which is what pushes its first line to the item's text.
            bullet = None
            style["indentFirstLine"] = style.get("indentStart", {})
        depth = bullet.get("nestingLevel", 0) if bullet else 0
        at = self._insert_text(at, "\t" * depth)
        breaks = self._break_next
        self._break_next = False
        for element in para.get("elements", []):
            if "textRun" in element:
                run = element["textRun"]
                raw = run.get("content", "")
                text = raw.rstrip("\n")
                clean = _PRIVATE.sub("", text)
                if clean != text:
                    self.lost["drawing"] += len(text) - len(clean)
                end = self._insert_text(at, clean)
                self._texts.append((at, end + (raw != text),
                                    self._text_style(run.get("textStyle", {}))))
                at, shown = end, shown + clean
            elif "footnoteReference" in element:
                self.footnotes.append(
                    (len(self._inserts), element["footnoteReference"]["footnoteId"]))
                self._inserts.append({"createFootnote": {
                    "location": {**self.where, "index": at}}})
                at, shown = at + 1, shown + "[note]"
            elif "inlineObjectElement" in element:
                request = self._picture(
                    element["inlineObjectElement"]["inlineObjectId"], at)
                if request is None:
                    self.lost["picture"] += 1
                    continue
                self._inserts.append(request)
                at, shown = at + 1, shown + "[picture]"
            elif "equation" in element:
                self.lost["equation (shown as its TeX)"] += 1
                tex = self.maths.pop(0) if self.maths else "[equation]"
                end = self._insert_text(at, tex)
                self._texts.append((at, end, {}))
                at, shown = end, shown + tex
            elif "horizontalRule" in element:
                style["borderBottom"] = _RULE
            elif "pageBreak" in element:
                self._break_next = True
            else:
                kind = next((k for k in element
                             if k not in ("startIndex", "endIndex")), "element")
                self.lost[kind] += 1
        if breaks:
            style["pageBreakBefore"] = True
        if self.in_body and not in_table and shown.strip() and (
                style.get("namedStyleType") == "HEADING_1"):
            # A file of several chapters starts each on a new page; what
            # stands above the first one (a title page's author) stays.
            if self._chapters:
                style["pageBreakBefore"] = True
            self._chapters += 1
        if first:     # the tab itself starts the page
            style["pageBreakBefore"] = False
        # A marker request reads an indent as nesting, so a list item takes
        # its indents only after it (_list_requests).
        self._paras.append((start, at + 1, {
            k: v for k, v in style.items()
            if not (bullet and k in ("indentStart", "indentFirstLine"))},
            self.in_body and not in_table))
        if shown.strip():
            self.expect.append(shown)
        return {"start": start, "end": at, "bullet": bullet, "tabs": depth,
                "style": style}

    def _text_style(self, style: dict) -> dict:
        kept = {k: v for k, v in style.items() if k in TEXT_FIELDS and v != {}}
        if "link" in kept and not kept["link"].get("url"):
            del kept["link"]
            self.lost["link to another place in the text"] += 1
        return kept

    def _picture(self, object_id: str, at: int) -> dict | None:
        if not self.in_body:
            return None      # Google takes no picture in a footnote
        found = (self.source.get("inlineObjects", {}).get(object_id, {})
                 .get("inlineObjectProperties", {}).get("embeddedObject", {}))
        uri = found.get("imageProperties", {}).get("contentUri")
        if not uri:
            return None
        return {"insertInlineImage": {
            "location": {**self.where, "index": at}, "uri": uri,
            **({"objectSize": found["size"]} if found.get("size") else {})}}

    def _table(self, table: dict, at: int) -> int:
        """insertTable puts a newline at `at` and the table after it; an
        empty table is 1 (start) + per row 1 + per cell 2 (the cell and
        its empty paragraph) + 1 (end)."""
        rows = table.get("tableRows", [])
        cols = max((len(r.get("tableCells", [])) for r in rows), default=0)
        if not rows or not cols:
            return at
        self._inserts.append({"insertTable": {
            "rows": len(rows), "columns": cols,
            "location": {**self.where, "index": at}}})
        begin = at + 1
        here = begin + 1
        for r, row in enumerate(rows):
            here += 1
            cells = row.get("tableCells", [])
            for c in range(cols):
                here += 1
                if c < len(cells):
                    here = self.write(cells[c].get("content", []), here,
                                      in_table=True)
                    self._cell_style(cells[c].get("tableCellStyle", {}),
                                     begin, r, c)
                here += 1
        for c, prop in enumerate(table.get("tableStyle", {})
                                 .get("tableColumnProperties", [])[:cols]):
            if prop.get("widthType") == "FIXED_WIDTH" and prop.get("width"):
                self._tables.append({"updateTableColumnProperties": {
                    "tableStartLocation": {**self.where, "index": begin},
                    "columnIndices": [c],
                    "tableColumnProperties": {"widthType": "FIXED_WIDTH",
                                              "width": prop["width"]},
                    "fields": "widthType,width"}})
        return here + 1

    def _cell_style(self, style: dict, table: int, row: int, col: int) -> None:
        """What the import leaves out it draws as nothing; insertTable's own
        cells have black borders and padding, so nothing is said aloud."""
        zero = {"magnitude": 0, "unit": "PT"}
        none = {"width": zero, "dashStyle": "SOLID",
                "color": {"color": {"rgbColor": {}}}}
        kept = {k: style.get(k) or (none if k.startswith("border") else zero)
                for k in CELL_FIELDS if k.startswith(("border", "padding"))}
        kept.update({k: style[k] for k in ("backgroundColor",
                                           "contentAlignment") if style.get(k)})
        self._tables.append({"updateTableCellStyle": {
            "tableCellStyle": kept, "fields": ",".join(sorted(kept)),
            "tableRange": {"rowSpan": 1, "columnSpan": 1, "tableCellLocation": {
                "tableStartLocation": {**self.where, "index": table},
                "rowIndex": row, "columnIndex": col}}}})

    # -- lists

    def _level(self, bullet: dict) -> dict:
        levels = (self.source.get("lists", {}).get(bullet.get("listId"), {})
                  .get("listProperties", {}).get("nestingLevels", []))
        at = bullet.get("nestingLevel", 0)
        return levels[at] if at < len(levels) else {}

    def _numbered(self, bullet: dict) -> bool:
        return self._level(bullet).get("glyphType") not in (
            None, "NONE", "GLYPH_TYPE_UNSPECIFIED")

    def _marked(self, bullet: dict) -> bool:
        level = self._level(bullet)
        return self._numbered(bullet) or level.get("glyphSymbol", "•") != " "

    def _group_lists(self, lines: list[dict]) -> None:
        """Runs of list items, a run going on over plain paragraphs when
        its own list resumes after them, so its numbers go on too."""
        groups: list[list[dict]] = []
        gap: list[dict] = []
        for line in lines:
            if not line["bullet"]:
                gap.append(line)
                continue
            ids = {x["bullet"]["listId"] for x in groups[-1] if x["bullet"]
                   } if groups else set()
            if groups and (not gap or line["bullet"]["listId"] in ids):
                groups[-1] += [*gap, line]
            else:
                groups.append([line])
            gap = []
        for group in groups:
            self._lists.append((group[0]["start"], self._list_requests(group)))

    def _list_requests(self, group: list[dict]) -> list[dict]:
        items = [x for x in group if x["bullet"]]
        level = self._level(items[0]["bullet"])
        numbered = self._numbered(items[0]["bullet"])
        marks = ("DECIMAL", "ALPHA", "ROMAN") if numbered else (None,) * 3
        if any((self._level(b).get("glyphType") if self._numbered(b) else None)
               != marks[b.get("nestingLevel", 0) % 3]
               for b in (x["bullet"] for x in items)):
            self.lost["nested list (its markers are Google's own)"] += 1
        if numbered and level.get("startNumber", 1) > 1:
            self.lost["list that does not start at 1"] += 1
        preset = "BULLET_DISC_CIRCLE_SQUARE"
        if numbered:
            preset = "NUMBERED_DECIMAL_ALPHA_ROMAN"
            if level.get("glyphFormat", "").endswith(")"):
                preset += "_PARENS"
        out = [{"createParagraphBullets": {
            "range": self._range(group[0]["start"], group[-1]["end"] + 1),
            "bulletPreset": preset}}]
        eaten = 0
        for line in group:
            start = line["start"] - eaten
            eaten += line["tabs"]
            end = line["end"] - eaten + 1
            style = dict(line["style"])
            if not line["bullet"]:
                out.append({"deleteParagraphBullets": {
                    "range": self._range(start, end)}})
            else:
                own = self._level(line["bullet"])
                style.update({k: style.get(k) or own.get(k, {})
                              for k in ("indentStart", "indentFirstLine")})
            # The marker request also resets the indents and the spacing.
            fields = ("indentStart", "indentFirstLine", "spacingMode")
            out.append({"updateParagraphStyle": {
                "range": self._range(start, end),
                "paragraphStyle": paragraph_style(style, fields),
                "fields": ",".join(fields)}})
        return out

    # -- all of it

    def requests(self) -> list[dict]:
        out = [*self._inserts, *self._tables]
        for start, end, (style, body) in _runs(
                [(s, e, (st, b)) for s, e, st, b in self._paras]):
            fields = PARA_FIELDS + (("pageBreakBefore",) if body else ())
            out.append({"updateParagraphStyle": {
                "range": self._range(start, end),
                "paragraphStyle": paragraph_style(style, fields),
                "fields": ",".join(fields)}})
        for start, end, style in _runs(self._texts):
            if end > start:
                out.append({"updateTextStyle": {
                    "range": self._range(start, end), "textStyle": style,
                    "fields": ",".join(TEXT_FIELDS)}})
        for _, requests in sorted(self._lists, key=lambda x: -x[0]):
            out += requests
        return out


def _runs(spans: list[tuple]) -> list[tuple]:
    """Adjacent spans with an equal style, joined."""
    out: list[tuple] = []
    for start, end, style in spans:
        if out and out[-1][1] == start and out[-1][2] == style:
            out[-1] = (out[-1][0], end, style)
        else:
            out.append((start, end, style))
    return out


def paragraph_style(style: dict, fields: tuple[str, ...]) -> dict:
    """The writable part of a paragraph style as the API returned it. A
    border of no width is how it returns "none" and is left out: the
    field is still named in the request, which clears it."""
    return {k: v for k, v in style.items()
            if k in fields and v != {} and not (
                k in BORDERS and not v.get("width", {}).get("magnitude"))}


# ------------------------------------------------------- one page, one tab

def split_pages(content: list[dict], count: int) -> list[list[dict]]:
    """The imported body cut at the marker paragraphs. What Word's own
    title block puts before the first marker opens the first page."""
    pages: list[list[dict]] = [[]]
    seen = 0
    for item in content:
        text = "".join(e.get("textRun", {}).get("content", "")
                       for e in item.get("paragraph", {}).get("elements", []))
        if text.strip() == f"{PAGE_MARK}{seen:04d}":
            seen += 1
            if seen > 1:
                pages.append([])
            continue
        pages[-1].append(item)
    if seen != count:
        raise RuntimeError(f"Google's import of the export has {seen} of its "
                           f"{count} files; nothing was written to the Doc")
    return [_trimmed(p) for p in pages]


def _trimmed(content: list[dict]) -> list[dict]:
    def blank(item: dict) -> bool:
        return "table" not in item and all(
            not e["textRun"].get("content", "").strip() if "textRun" in e
            else False for e in item.get("paragraph", {}).get("elements", []))
    out = list(content)
    while out and blank(out[-1]):
        out.pop()
    return out


def _math(text: str) -> list[str]:
    """The math spans of a page's markdown, in order, delimiters kept."""
    both = re.compile(f"(?s:{DISPLAY_MATH.pattern})|{INLINE_MATH.pattern}")
    return [m.group(0) for m in both.finditer(text)]


def style_requests(source: dict, tab_id: str) -> list[dict]:
    """Give the tab the import's page size, margins and named styles, in
    page view."""
    style = {k: v for k, v in source.get("documentStyle", {}).items()
             if k in PAGE_STYLE}
    style["documentFormat"] = {"documentMode": "PAGES"}
    out = [{"updateDocumentStyle": {
        "tabId": tab_id, "documentStyle": style,
        "fields": ",".join(sorted(style))}}]
    para = tuple(f for f in PARA_FIELDS if f != "namedStyleType"
                 ) + ("pageBreakBefore",)
    chars = tuple(f for f in TEXT_FIELDS if f != "link")
    for named in source.get("namedStyles", {}).get("styles", []):
        text = {k: v for k, v in named.get("textStyle", {}).items()
                if k in chars and v != {}}
        lines = paragraph_style(named.get("paragraphStyle", {}), para)
        out.append({"updateNamedStyle": {
            "tabId": tab_id,
            "namedStyle": {"namedStyleType": named["namedStyleType"],
                           "textStyle": text, "paragraphStyle": lines},
            "fields": ",".join(["namedStyleType",
                                *(f"textStyle.{k}" for k in chars),
                                *(f"paragraphStyle.{k}" for k in para)])}})
    return out


def _clear_requests(tab: dict) -> list[dict]:
    content = tab["body"].get("body", {}).get("content", [])
    end = content[-1]["endIndex"] if content else 2
    out: list[dict] = []
    if end > 2:
        out.append({"deleteContentRange": {"range": {
            "tabId": tab["id"], "startIndex": 1, "endIndex": end - 1}}})
    # What is left is one paragraph, which hands its list marker on to
    # whatever is inserted into it.
    out.append({"deleteParagraphBullets": {"range": {
        "tabId": tab["id"], "startIndex": 1, "endIndex": 2}}})
    return out


def fill_tab(docs_service, doc_id: str, tab: dict, source: dict,
             content: list[dict], page: DocPage) -> Segment:
    """Replace one tab's body with one page. The text goes in one call,
    so a failure leaves the old text or the new; the footnotes' words
    need the ids that call returns and go in a second."""
    body = Segment(source, tab["id"], maths=_math(page.text))
    body.write(content, 1)
    before = _clear_requests(tab) + style_requests(source, tab["id"])
    reply = _execute(docs_service.documents().batchUpdate(
        documentId=doc_id, body={"requests": before + body.requests()}))
    replies = reply.get("replies", [])
    notes: list[dict] = []
    for number, note_id in body.footnotes:
        new_id = replies[len(before) + number]["createFootnote"]["footnoteId"]
        note = Segment(source, tab["id"], new_id, maths=body.maths)
        note.write(source.get("footnotes", {}).get(note_id, {})
                   .get("content", []), 0)
        notes.append({"deleteContentRange": {"range": {   # Google's own space
            "tabId": tab["id"], "segmentId": new_id,
            "startIndex": 0, "endIndex": 1}}})
        notes += note.requests()
        body.lost.update(note.lost)
        body.expect += note.expect
    if notes:
        _execute(docs_service.documents().batchUpdate(
            documentId=doc_id, body={"requests": notes}))
    return body


def shown_text(body: dict) -> list[str]:
    """A tab's non-empty paragraphs as `Segment.expect` writes them, its
    footnotes after them in reference order."""
    out: list[str] = []
    notes: list[str] = []

    def walk(content: list[dict]) -> None:
        for item in content:
            for row in item.get("table", {}).get("tableRows", []):
                for cell in row.get("tableCells", []):
                    walk(cell.get("content", []))
            line = ""
            for e in item.get("paragraph", {}).get("elements", []):
                if "textRun" in e:
                    line += e["textRun"].get("content", "").rstrip("\n")
                elif "footnoteReference" in e:
                    line += "[note]"
                    notes.append(e["footnoteReference"]["footnoteId"])
                elif "inlineObjectElement" in e:
                    line += "[picture]"
            if line.strip():
                out.append(line)

    walk(body.get("body", {}).get("content", []))
    for note_id in list(notes):
        walk(body.get("footnotes", {}).get(note_id, {}).get("content", []))
    return out


# ------------------------------------------------------------- page marks

def _part(body: dict, kind: str) -> tuple[str | None, list[dict]]:
    """(id, elements of its first paragraph) of a tab's header or footer."""
    part_id = body.get("documentStyle", {}).get(f"default{kind}Id")
    part = body.get(f"{kind.lower()}s", {}).get(part_id, {})
    paras = [c["paragraph"] for c in part.get("content", []) if "paragraph" in c]
    return (part_id if part else None), (paras[0]["elements"] if paras else [])


def _footer_text(body: dict) -> str:
    return "".join(e.get("textRun", {}).get("content", "")
                   for e in _part(body, "Footer")[1]).strip()


def _has_number(body: dict) -> bool:
    return any("autoText" in e for e in _part(body, "Footer")[1])


def _mark_pictures(body: dict) -> list[str]:
    part_id, _ = _part(body, "Header")
    return [i for c in body.get("headers", {}).get(part_id, {}).get("content", [])
            for i in c.get("paragraph", {}).get("positionedObjectIds", [])]


def _has_diagonal(body: dict) -> bool:
    return bool(_mark_pictures(body)) or any(
        DRAWING in e.get("textRun", {}).get("content", "")
        for e in _part(body, "Header")[1])


def mark_requests(tab: dict, watermark: str, picture: str | None) -> list[dict]:
    """Make a tab's footer and diagonal say `watermark`. A tab whose
    footer already says it is left as it is. A diagonal that names
    someone else and cannot be replaced is taken out."""
    body, tab_id = tab["body"], tab["id"]
    header_id, _ = _part(body, "Header")
    footer_id, elements = _part(body, "Footer")
    if not watermark:
        return ([{"deleteHeader": {"headerId": header_id, "tabId": tab_id}}]
                if header_id else []) + (
                [{"deleteFooter": {"footerId": footer_id, "tabId": tab_id}}]
                if footer_id else [])
    if watermark in _footer_text(body):
        return []
    out: list[dict] = []
    if header_id:
        pictures = _mark_pictures(body)
        if pictures and picture:
            out += [{"replaceImage": {"imageObjectId": i, "uri": picture,
                                      "imageReplaceMethod": "CENTER_CROP",
                                      "tabId": tab_id}} for i in pictures]
        elif not pictures or _footer_text(body).find(PLACEHOLDER) < 0:
            out.append({"deleteHeader": {"headerId": header_id,
                                         "tabId": tab_id}})
    where = {"tabId": tab_id, "segmentId": footer_id}
    number = next((e.get("startIndex", 0) for e in elements if "autoText" in e),
                  None)
    end = number if number is not None else (
        elements[-1]["endIndex"] - 1 if elements else 0)
    text = watermark + ("   Page " if number is not None else "")
    if end:
        out.append({"deleteContentRange": {"range": {
            **where, "startIndex": 0, "endIndex": end}}})
    size = _utf16_len(text)
    return out + [
        {"insertText": {"location": {**where, "index": 0}, "text": text}},
        {"updateTextStyle": {
            "range": {**where, "startIndex": 0,
                      "endIndex": size + (number is not None)},
            "textStyle": {"fontSize": {"magnitude": 9, "unit": "PT"}},
            "fields": "fontSize"}},
        {"updateParagraphStyle": {
            "range": {**where, "startIndex": 0, "endIndex": size},
            "paragraphStyle": {"alignment": "CENTER"}, "fields": "alignment"}}]


_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_D = "http://schemas.openxmlformats.org/drawingml/2006"


def build_template(path: Path) -> None:
    """A blank one-page .docx whose import is the template's first tab:
    the placeholder and a page number in the footer, a picture behind the
    text in the header. The picture is placed from its column and
    paragraph: placed from the page or margin, Google imports it as a
    drawing the API cannot replace."""
    with tempfile.TemporaryDirectory() as tmp:
        png = Path(tmp) / "mark.png"
        docx_style.draw_watermark("CONFIDENTIAL", png)
        run = subprocess.run(["pandoc", "-f", "markdown", "-o", str(path)],
                             input="\n", capture_output=True, text=True)
        if run.returncode:
            raise RuntimeError(f"pandoc failed: {run.stderr.strip()[:400]}")
        docx_style.apply(path, PLACEHOLDER)
        with zipfile.ZipFile(path) as z:
            files = {n: z.read(n) for n in z.namelist()}
        side = docx_style.MARK_PT * 12700
        files[docx_style.HEADER_PART] = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<w:hdr xmlns:w="{_W}" xmlns:r="{_R}" '
            f'xmlns:wp="{_D}/wordprocessingDrawing" xmlns:a="{_D}/main" '
            f'xmlns:pic="{_D}/picture"><w:p><w:r><w:drawing>'
            '<wp:anchor distT="0" distB="0" distL="0" distR="0" simplePos="0" '
            'relativeHeight="0" behindDoc="1" locked="0" layoutInCell="1" '
            'allowOverlap="1"><wp:simplePos x="0" y="0"/>'
            '<wp:positionH relativeFrom="column"><wp:posOffset>0</wp:posOffset>'
            '</wp:positionH><wp:positionV relativeFrom="paragraph">'
            f'<wp:posOffset>{126 * 12700}</wp:posOffset></wp:positionV>'
            f'<wp:extent cx="{side}" cy="{side}"/>'
            '<wp:effectExtent l="0" t="0" r="0" b="0"/><wp:wrapNone/>'
            '<wp:docPr id="77" name="mark"/><a:graphic><a:graphicData '
            f'uri="{_D}/picture"><pic:pic><pic:nvPicPr>'
            '<pic:cNvPr id="77" name="mark"/><pic:cNvPicPr/></pic:nvPicPr>'
            '<pic:blipFill><a:blip r:embed="rId1"/><a:stretch><a:fillRect/>'
            '</a:stretch></pic:blipFill><pic:spPr><a:xfrm><a:off x="0" y="0"/>'
            f'<a:ext cx="{side}" cy="{side}"/></a:xfrm><a:prstGeom prst="rect">'
            '<a:avLst/></a:prstGeom></pic:spPr></pic:pic></a:graphicData>'
            '</a:graphic></wp:anchor></w:drawing></w:r></w:p></w:hdr>').encode()
        files["word/_rels/" + docx_style.HEADER_PART.split("/")[1] + ".rels"] = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/'
            f'2006/relationships"><Relationship Id="rId1" Type="{_R}/image" '
            'Target="media/mark.png"/></Relationships>').encode()
        files["word/media/mark.png"] = png.read_bytes()
        types = files["[Content_Types].xml"].decode()
        if 'Extension="png"' not in types:
            types = re.sub(r"(<Types[^>]*>)", r'\1<Default Extension="png" '
                           'ContentType="image/png"/>', types, count=1)
        files["[Content_Types].xml"] = types.encode()
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
            for name, data in files.items():
                z.writestr(name, data)


def template_tabs(doc: dict) -> int:
    """How many of a template's tabs carry both marks."""
    return sum(_has_number(t["body"]) and bool(_mark_pictures(t["body"]))
               for t in flat_tabs(doc))


def doctor_check() -> dict:
    """`authorlm doctor`: the diagonal mark can be drawn."""
    from importlib.util import find_spec

    ok = find_spec("PIL") is not None
    return {"name": "Google Doc watermark", "ok": ok,
            "state": "ready" if ok else "Pillow is not installed",
            "detail": "a watermarked 'export docx --upload --as-doc' draws its "
                      "diagonal mark with Pillow",
            "fix": "" if ok else "pip install pillow"}


# ----------------------------------------------------------- the whole Doc

def write_doc(docs_service, doc_id: str, imported: dict, pages: list[DocPage],
              watermark: str, remembered: dict[str, str]) -> Written:
    """Make the Doc hold exactly `pages`, one tab each, from the imported
    Doc build. Safe to run again: every step brings the Doc to the same
    state, whatever an earlier run left."""
    source = flat_tabs(imported)[0]["body"]
    picture = None
    parts = split_pages(source.get("body", {}).get("content", []),
                        len(pages) + 1)
    for item in parts.pop():       # after the last page: the diagonal mark
        for e in item.get("paragraph", {}).get("elements", []):
            found = source.get("inlineObjects", {}).get(
                e.get("inlineObjectElement", {}).get("inlineObjectId"), {})
            picture = picture or (found.get("inlineObjectProperties", {})
                                  .get("embeddedObject", {})
                                  .get("imageProperties", {}).get("contentUri"))

    def read() -> list[dict]:
        return flat_tabs(_execute(docs_service.documents().get(
            documentId=doc_id, includeTabsContent=True)))

    def send(requests: list[dict]) -> list[dict]:
        if not requests:
            return []
        return _execute(docs_service.documents().batchUpdate(
            documentId=doc_id, body={"requests": requests})).get("replies", [])

    tabs = read()
    ids = assign_tabs(tabs, pages, remembered)
    missing = [p for p in pages if ids[p.name] is None]
    for page, reply in zip(missing, send(
            [{"addDocumentTab": {"tabProperties": {"title": p.title}}}
             for p in missing])):
        ids[page.name] = reply["addDocumentTab"]["tabProperties"]["tabId"]
    if missing:
        tabs = read()
    send(arrange_requests(tabs, pages, ids))
    by_id = {t["id"]: t for t in read()}
    if watermark:
        bare = [i for i in by_id if not _part(by_id[i]["body"], "Footer")[0]]
        send([{"createFooter": {"type": "DEFAULT", "sectionBreakLocation": {
            "tabId": i, "index": 0}}} for i in bare])
        if bare:
            by_id = {t["id"]: t for t in read()}
    lost: Counter = Counter()
    expect: dict[str, list[str]] = {}
    for page, content in zip(pages, parts):
        tab = by_id[ids[page.name]]
        send(mark_requests(tab, watermark, picture))
        segment = fill_tab(docs_service, doc_id, tab, source, content, page)
        lost.update(segment.lost)
        expect[page.name] = segment.expect

    after = read()
    by_id = {t["id"]: t for t in after}
    for page in pages:
        got = shown_text(by_id[ids[page.name]]["body"])
        if got != expect[page.name]:
            at = next((i for i, (a, b) in enumerate(
                zip(got, expect[page.name])) if a != b),
                min(len(got), len(expect[page.name])))
            raise RuntimeError(
                f"the tab '{page.title}' does not match the export at "
                f"paragraph {at + 1} ({len(got)} paragraphs, expected "
                f"{len(expect[page.name])}). Run the export again before "
                "sharing the Doc")
    marked = after if watermark else []
    return Written(
        tabs=tuple((t["depth"], t["title"]) for t in after),
        tab_ids=dict(ids), lost=dict(lost),
        no_number=tuple(t["title"] for t in marked if not _has_number(t["body"])),
        no_diagonal=tuple(t["title"] for t in marked
                          if not _has_diagonal(t["body"])))
