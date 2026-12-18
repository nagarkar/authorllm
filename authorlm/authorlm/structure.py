"""Manuscript structure: the TOC as authoritative reading order.

`toc.toml` in the manuscript root is the *structural* source of truth:
its ordered `[[chapter]]` tables define the reading order that every
ordering-sensitive computation uses — first mentions, prerequisite gaps,
definition precedence (the first location in reading order is a concept's
primary location), plan placement, and hierarchical extraction chunks.

Shape (order = document order; depth via `parent`; attributes ride along):

    [[chapter]]
    file = "title.md"
    matter = "front"

    [[chapter]]
    file = "preface.md"
    parent = "chapter1.md"
    matter = "front"

`matter` is per-file: front | main (default) | back. Deterministic
filters key off it — front matter is a window (prerequisite scanning
ignores it), back matter is reference (manifest statistics split on it).

Files not referenced fall to the end alphabetically and are flagged in
the briefing. Without a parseable toc.toml, reading order is alphabetical
(the historical behavior).

toc.toml itself is versioned and diffed like any file, but excluded from
all concept scanning — it is structure, not content.
"""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path

TOC_FILENAME = "toc.toml"

MATTER_VALUES = ("front", "main", "back")

# Sidecars: structural, but MARKDOWN and Doc-mirrored (§15.22). The
# author edits `pronunciations.md` in the Doc exactly like an essay, and
# it is never part of the book.
#
# The flag is the FILENAME, in this tuple, and not a marker inside the
# file. A marker can be deleted by a careless Doc edit or eaten by a
# round trip, and the failure mode is that the dictionary silently
# reclassifies as an essay and SHIPS INSIDE THE BOOK — the same argument
# that gave `_filters/` and `_lenses/` two directories instead of one
# with a kind marker, applied to a file. `toc.toml` uses a filename for
# the same reason. A configurable name is not supported and not wanted:
# one manuscript, one dictionary.
SIDECAR_FILES = ("pronunciations.md",)


_HEADING_RE = re.compile(r"^(#{1,6})\s", re.M)


def first_heading_level(text: str) -> int | None:
    """Level of the first markdown heading in a file (1 for '#'), or None
    when the file has no heading."""
    match = _HEADING_RE.search(text)
    return len(match.group(1)) if match else None


def is_continuation(name: str, text: str, level: int | None) -> bool:
    """A continuation file carries on the essay before it instead of
    starting a new one: its first heading is at `level` or deeper (the
    manuscript's export setting `continuation_level`; None = no file is a
    continuation). The title page never is. Exports run it on without a
    page break and the audiobook folds it into the previous chapter."""
    if not level or name == "title.md":
        return False
    found = first_heading_level(text)
    return found is not None and found >= level


def title_of(text: str) -> str:
    for line in (text or "").split("\n"):
        s = line.strip()
        if s.startswith("#"):
            return s.lstrip("#").strip().strip("*").strip()
    return ""


def find_file(files: dict[str, str], file: str) -> str:
    rel = next((r for r in files if r == file or r.endswith("/" + file)
                or Path(r).name == file), None)
    if rel is None:
        raise LookupError(f"'{file}' is not a manuscript file")
    return rel


def is_sidecar(name: str) -> bool:
    """Structural, but markdown and Doc-mirrored.

    A separate predicate from `is_structural` rather than an inline
    literal, because exactly one site must NOT exclude it — the Doc tab
    list (`gdocs._reading_order_files`) — and that site has to be
    greppable."""
    return name in SIDECAR_FILES


def is_structural(name: str) -> bool:
    return name == TOC_FILENAME or is_sidecar(name)


def refuse_sidecar(name: str) -> None:
    """The named refusal, shared by every verb that could be pointed at
    the dictionary and must not run on it: `filter run|prelude|record|
    settle`, `lens run`, and `intent --scope`.

    Every one of these ALREADY refuses through the generic
    "not in the manuscript's reading order" path — the sidecar is out of
    the reading order, so the exclusion is structural rather than
    conditional. But that wording is misleading for a file that plainly
    exists and that the author can see as a tab in their own Doc, so the
    refusal says what the file IS and where the work actually happens.
    One helper rather than three, so the three cannot drift."""
    if is_sidecar(name):
        raise ValueError(
            f"{name} is the pronunciation dictionary, not an essay — no "
            f"filter, no lens and no critique pass runs on it, and it "
            f"never ships inside the book. Edit it directly (or in its "
            f"Doc tab), or rule on proposed rows with 'proposal review'.")


def content_files(files: dict[str, str]) -> dict[str, str]:
    """Manuscript files that count as prose (structural files removed)."""
    return {k: v for k, v in files.items() if not is_structural(k)}


def toc_outside(toc_text: str) -> list[str]:
    """The `outside` list of toc.toml: files mirrored to the Doc that are
    not part of the book (papers, side pieces). An entry ending in '/'
    names a folder. [] when absent or unparseable."""
    try:
        data = tomllib.loads(toc_text or "")
    except (tomllib.TOMLDecodeError, TypeError):
        return []
    entries = data.get("outside", [])
    return [e for e in entries if isinstance(e, str) and e]


def is_outside(name: str, outside: list[str]) -> bool:
    """True when `name` is declared outside the book by `outside`."""
    return any(name == e or (e.endswith("/") and name.startswith(e))
               for e in outside)


def _toc_chapters(toc_text: str) -> list[dict]:
    """The ordered [[chapter]] tables, or [] when unparseable (liberal
    doctrine: a broken TOC degrades to alphabetical order, never raises)."""
    try:
        data = tomllib.loads(toc_text)
    except (tomllib.TOMLDecodeError, TypeError):
        return []
    chapters = data.get("chapter", [])
    return [c for c in chapters if isinstance(c, dict) and c.get("file")]


def parse_toc_tree(toc_text: str) -> list[tuple[str, int]]:
    """Ordered (filename, depth) entries from toc.toml. Depth derives
    from the `parent` chain; entries whose parent is absent or forward-
    referenced sit at the root."""
    depth_of: dict = {}
    out: list[tuple[str, int]] = []
    for c in _toc_chapters(toc_text):
        parent = c.get("parent")
        depth = depth_of.get(parent, -1) + 1 if parent else 0
        depth_of[c["file"]] = depth
        out.append((c["file"], depth))
    return out


def toc_attrs(toc_text: str) -> dict[str, dict]:
    """Per-file attributes riding on the TOC (everything but file/parent)."""
    return {c["file"]: {k: v for k, v in c.items()
                        if k not in ("file", "parent")}
            for c in _toc_chapters(toc_text)}



# A file only the owner edits (owner ruling 2026-11-25 on the Sermons: "I
# don't want to change the sermons at all at this stage. All further edits
# there will be by me manually."). `edits = "owner"` on the file's
# [[chapter]] entry, a toc key and not a marker in the file, for the
# reason SIDECAR_FILES gives: a Doc round trip cannot eat it. Every road
# that writes to a file without the owner's hand checks it and declines
# with `owner_edits_reason`: filter run/prelude/record/apply/push, lens
# run and push, morph push, the critique pass, revise stage, an agent
# step's landing or draft, a developmental edit's apply, and the Lint
# view's fixes; the Filters and Lint views show the reason. Not checked,
# by design: the owner's own edits in the Doc, `doc pull` of them, and the
# audiobook page's paragraph editor, where the owner types the text.
# `register = "protected"` is a different key: it keeps a lens off the
# file's VOICE and nothing else.
OWNER_EDITS_KEY = "edits"
OWNER_EDITS_VALUE = "owner"


def owner_edits_files(toc_text: str) -> list[str]:
    """Files whose toc entry says `edits = "owner"`, in toc order."""
    return [f for f, a in toc_attrs(toc_text).items()
            if a.get(OWNER_EDITS_KEY) == OWNER_EDITS_VALUE]


def owner_edits_reason(toc_text: str, file: str) -> str | None:
    """Why no automated pass may write to `file`, or None. Matches by file
    name, as toc entries name files."""
    name = Path(file).name
    if file not in owner_edits_files(toc_text) and name not in owner_edits_files(toc_text):
        return None
    return (f'{name} is marked edits = "owner" in toc.toml: the owner edits '
            f"it by hand, so no automated pass writes to it (owner ruling "
            f"2026-11-25). His edits in the Doc and 'doc pull' still work.")


def decline_owner_edits(root, file: str, road: str = "") -> None:
    """Raise ValueError with the reason when `file` under the manuscript
    folder `root` is the owner's alone."""
    try:
        toc_text = (Path(root) / TOC_FILENAME).read_text(encoding="utf-8")
    except OSError:
        return
    why = owner_edits_reason(toc_text, file)
    if why:
        raise ValueError(f"{road + ': ' if road else ''}nothing was changed. {why}")


# The `summary` key of a [[chapter]] entry: one sentence, hidden from the
# reader, stating what the essay argues. It is the developmental edit's
# standard of drift (devedit.essay_pack carries it to every checker) and the
# source of the synopsis's per-essay lines. Nothing that renders the book
# reads it: exports, Doc tabs and audio take text from the essay files, and
# toc.toml itself is never a tab.
SUMMARY_KEY = "summary"


def _summary_problem(file: str, value: object) -> str | None:
    if not isinstance(value, str):
        return f"toc.toml: {file}: summary must be a string"
    if not value.strip():
        return f"toc.toml: {file}: summary is empty"
    if "\n" in value.strip() or "\r" in value:
        return f"toc.toml: {file}: summary must be one line"
    return None


def toc_problems(toc_text: str) -> list[str]:
    """What is wrong with the TOC's per-file keys that a reader would not
    see: today, each `summary` that is not a non-empty one-line string."""
    return [p for c in _toc_chapters(toc_text) if SUMMARY_KEY in c
            for p in [_summary_problem(c["file"], c[SUMMARY_KEY])] if p]


def toc_summaries(toc_text: str) -> dict[str, str]:
    """filename -> its valid `summary` (an invalid one is left out and
    named by `toc_problems`)."""
    return {c["file"]: c[SUMMARY_KEY].strip() for c in _toc_chapters(toc_text)
            if SUMMARY_KEY in c
            and _summary_problem(c["file"], c[SUMMARY_KEY]) is None}


def toc_summary(toc_text: str, file: str) -> str | None:
    return toc_summaries(toc_text).get(file)


# A page whose heading names it but is not printed as a title (owner). A
# copyright page and a dedication carry no heading in a book, and a closing
# line is a sentence, not a title; yet every chapter tab of the Doc must
# open with a heading (gdocs.check_tab_anchors), and the contents list and
# the tab are named from it. So the heading stays in the file and the Doc,
# and `heading` on the file's [[chapter]] entry in toc.toml says how an
# ebook sets it: "hidden" leaves it off the page (the contents list still
# names the page), "plain" sets it as an ordinary paragraph. Default: a
# title. An ebook and a Word file follow it; a print PDF still sets the heading.
HEADING_KEY = "heading"
HEADING_VALUES = ("hidden", "plain")


def heading_styles(toc_text: str) -> dict[str, str]:
    """file -> "hidden" or "plain", for the files whose toc entry sets
    `heading` to one of them. Any other value raises ValueError naming the
    file, so a misspelling is not silently printed as a title."""
    out: dict[str, str] = {}
    for file, attrs in toc_attrs(toc_text).items():
        if HEADING_KEY not in attrs:
            continue
        value = attrs[HEADING_KEY]
        if value not in HEADING_VALUES:
            raise ValueError(
                f"toc.toml: {file} has heading = {value!r}; use "
                + " or ".join(f'"{v}"' for v in HEADING_VALUES)
                + ", or leave it out for a title")
        out[file] = value
    return out


TAB_TITLE_KEY = "tab_title"


def tab_titles(toc_text: str) -> dict[str, str]:
    """file → the name its tab has in a Google Doc export, for the files
    whose first heading does not name the whole file (`tab_title` on the
    [[chapter]] entry). The text itself is untouched."""
    return {file: " ".join(attrs[TAB_TITLE_KEY].split())
            for file, attrs in toc_attrs(toc_text).items()
            if isinstance(attrs.get(TAB_TITLE_KEY), str)
            and attrs[TAB_TITLE_KEY].strip()}


def matter_map(files: dict[str, str]) -> dict[str, str]:
    """filename → front|main|back for the manuscript's files, from the
    TOC's `matter` attribute (default main; unknown values read as main)."""
    attrs = toc_attrs(files.get(TOC_FILENAME) or "")
    return {name: (attrs.get(name, {}).get("matter")
                   if attrs.get(name, {}).get("matter") in MATTER_VALUES
                   else "main")
            for name in content_files(files)}


def serialize_toc_tree(entries: list[tuple[str, int]],
                       attrs: dict[str, dict] | None = None,
                       outside: list[str] | None = None) -> str:
    """toc.toml text for ordered (filename, depth) entries, carrying the
    given per-file attributes and the `outside` list through (Doc-side
    reorders must not strip matter assignments or out-of-book files)."""
    lines = ["# Table of contents — structural: order is reading order.",
             "# matter = \"front\" | \"main\" (default) | \"back\""]
    if outside:
        lines += ["# outside: Doc tabs that are not part of the book "
                  "(a trailing / names a folder).",
                  "outside = [" + ", ".join(f'"{e}"' for e in outside)
                  + "]"]
    parents = tree_to_parents(entries)
    for name, parent in parents:
        lines += ["", "[[chapter]]", f'file = "{name}"']
        if parent:
            lines.append(f'parent = "{parent}"')
        for key, value in sorted(((attrs or {}).get(name) or {}).items()):
            if isinstance(value, str):
                # A JSON string is a valid TOML basic string: quotes and
                # backslashes in a summary survive the round trip.
                lines.append(f"{key} = {json.dumps(value, ensure_ascii=False)}")
    return "\n".join(lines) + "\n"


# The placement sentinel for an essay that opens the book, spelled the
# same way summaries.PLACEMENT_START spells it. Not imported from there:
# summaries reads this module, and the cycle is not worth one string.
PLACEMENT_START = "start"

_TOC_CHAPTER_LINE = "[[chapter]]"


def _file_line_re(name: str) -> re.Pattern:
    return re.compile(rf'^\s*file\s*=\s*["\']{re.escape(name)}["\']\s*$')


_TOC_OUTSIDE_RE = re.compile(r"^[ \t]*outside[ \t]*=[ \t]*\[.*?\]", re.M | re.S)


def rename_toc_file(toc_text: str, old: str, new: str) -> str:
    """toc.toml with every reference to the file `old` naming `new`: its
    own `file =` line, each `parent =` line that points at it, and its
    entry in the `outside` list. PURE TEXT SUBSTITUTION on those lines
    alone, for the reason `insert_toc_entry` gives: comments, attributes
    and line endings the author wrote are never relaid. Text that does
    not mention `old` comes back unchanged."""
    quoted = rf'(["\']){re.escape(old)}\2'
    line = re.compile(rf'^(\s*(?:file|parent)\s*=\s*){quoted}(\s*)$', re.M)
    out = line.sub(lambda m: f"{m.group(1)}{m.group(2)}{new}{m.group(2)}"
                             f"{m.group(3)}", toc_text)
    entry = re.compile(rf'(["\']){re.escape(old)}\1')
    return _TOC_OUTSIDE_RE.sub(
        lambda m: entry.sub(lambda e: f"{e.group(1)}{new}{e.group(1)}",
                            m.group(0)), out)


def _descendants_of(chapters: list[dict], ancestor: str) -> set[str]:
    """Files whose parent chain reaches `ancestor`, in document order so
    a child of a descendant counts too."""
    found: set[str] = set()
    for c in chapters:
        parent = c.get("parent")
        if parent == ancestor or parent in found:
            found.add(c["file"])
    return found


def insert_toc_entry(toc_text: str, file: str,
                     after: str | None) -> tuple[str, str] | None:
    """Register `file` in toc.toml immediately after `after` (or, for the
    PLACEMENT_START sentinel, at the head). Returns
    `(new_toc_text, stanza)`, or None when the anchor cannot be found —
    the caller warns and prints the stanza rather than guessing.

    PURE TEXT INSERTION, deliberately: a `serialize_toc_tree` round trip
    would silently drop hand-written comments and every attribute the
    serializer does not know about (the live toc carries `matter` and
    `illustrations`). Nothing that was already in the file is rewritten.

    The stanza carries the anchor's `parent` — structural depth, which is
    deterministic — and nothing else. `matter` and the rest are semantic;
    the author sets them.

    When `after` has descendants in the toc, the new stanza goes after
    that whole subtree — not between the anchor and its first child. A
    wedged sibling would keep the children's written `parent =` lines
    but `tree_to_parents(parse_toc_tree(...))` (depth + document order)
    would reparent them under the new file, so the next Doc tab sync
    and any serialize round trip would steal the chapter's children.
    """
    # Split and re-join on the file's OWN dominant line ending. `splitlines`
    # + `"\n".join` silently relaid a CRLF toc in LF, rewriting every line
    # the insertion never touched — the exact thing K3's "never rewrites
    # anything it did not add" forbids. split/join on one separator is
    # lossless, trailing newline (or its absence) included.
    crlf = toc_text.count("\r\n")
    newline = "\r\n" if crlf > toc_text.count("\n") - crlf else "\n"
    lines = toc_text.split(newline)
    already = _file_line_re(file)
    if any(already.match(line) for line in lines):
        return toc_text, ""            # idempotent

    chapter_at = [i for i, line in enumerate(lines)
                  if line.strip() == _TOC_CHAPTER_LINE]
    stanza_lines = [_TOC_CHAPTER_LINE, f'file = "{file}"']

    if not after or after == PLACEMENT_START:
        parent = None
        insert_at = chapter_at[0] if chapter_at else len(lines)
        block = stanza_lines + [""]
    else:
        anchor = _file_line_re(after)
        anchor_at = next((i for i, line in enumerate(lines)
                          if anchor.match(line)), None)
        if anchor_at is None:
            return None
        chapters = _toc_chapters(toc_text)
        parent = next((c.get("parent") for c in chapters
                       if c.get("file") == after), None)
        if parent:
            stanza_lines.append(f'parent = "{parent}"')
        # After the anchor's whole subtree (anchor + descendants), not
        # merely the anchor stanza: see the docstring. Then back over
        # blanks and comments that belong to the NEXT table rather than
        # to the subtree we just left — stopping at a comment would drop
        # the new stanza between the comment and the table it describes.
        descendants = _descendants_of(chapters, after)
        last_file = after
        for c in chapters:
            if c["file"] in descendants:
                last_file = c["file"]
        last_at = next((i for i, line in enumerate(lines)
                        if _file_line_re(last_file).match(line)),
                       anchor_at)
        insert_at = next((i for i in chapter_at if i > last_at), len(lines))
        while insert_at > 0 and (not lines[insert_at - 1].strip()
                                 or lines[insert_at - 1].lstrip()
                                 .startswith("#")):
            insert_at -= 1
        block = [""] + stanza_lines

    new_lines = lines[:insert_at] + block + lines[insert_at:]
    return (newline.join(new_lines),
            newline.join(stanza_lines) + newline)


def tree_to_parents(entries: list[tuple[str, int]]) -> list[tuple]:
    """DFS (name, parent-name-or-None) pairs from (name, depth) entries —
    the comparable structure shared with the Doc's tab tree."""
    out: list[tuple] = []
    stack: list[tuple[str, int]] = []
    for name, depth in entries:
        while stack and stack[-1][1] >= depth:
            stack.pop()
        out.append((name, stack[-1][0] if stack else None))
        stack.append((name, depth))
    return out


def parents_to_tree(pairs: list[tuple]) -> list[tuple[str, int]]:
    """Inverse of tree_to_parents (pairs must be in DFS order)."""
    depth_of: dict = {None: -1}
    out: list[tuple[str, int]] = []
    for name, parent in pairs:
        depth = depth_of.get(parent, -1) + 1
        depth_of[name] = depth
        out.append((name, depth))
    return out


def reading_order(files: dict[str, str]) -> tuple[list[str], list[str]]:
    """(ordered content-file names, files-missing-from-toc).

    TOC order when toc.toml parses (depth-first flatten of the tree);
    alphabetical otherwise. Unlisted files are appended alphabetically
    and reported so the author can complete the TOC."""
    toc_text = files.get(TOC_FILENAME)
    outside = toc_outside(toc_text or "")
    names = sorted(n for n in content_files(files)
                   if not is_outside(n, outside))
    if not toc_text:
        return names, []
    ordered = [n for n, _ in parse_toc_tree(toc_text) if n in names]
    if not ordered:
        # Legacy formats (numbered lists, prose lines): scan for names.
        for line in toc_text.splitlines():
            for name in names:
                if name not in ordered and name in line:
                    ordered.append(name)
    if not ordered:
        return names, []
    unlisted = [n for n in names if n not in ordered]
    return ordered + unlisted, unlisted


def select_chapters(files: dict[str, str],
                    names: list[str]) -> list[str]:
    """The named chapters plus their TOC descendants, in reading order.

    Naming a parent means naming the part it heads — `ascending.md`
    selects the chapters filed under it. Names may omit the `.md`.
    Raises LookupError on a name the manuscript does not have."""
    order, _unlisted = reading_order(files)
    positions = {name: i for i, name in enumerate(order)}
    depths = dict(parse_toc_tree(files.get(TOC_FILENAME) or ""))

    wanted: set[str] = set()
    for raw in names:
        name = raw.strip()
        if name not in positions and f"{name}.md" in positions:
            name = f"{name}.md"
        if name not in positions and name in files:
            # A file declared outside the book is not in the reading
            # order, but naming it alone still builds it (--file).
            positions[name] = len(positions)
            order = order + [name]
        if name not in positions:
            raise LookupError(
                f"no such chapter '{raw}' (one of: {', '.join(order)})")
        wanted.add(name)
        # Descendants: the run of deeper entries following this one.
        depth = depths.get(name)
        if depth is None:
            continue
        for later in order[positions[name] + 1:]:
            if depths.get(later, 0) <= depth:
                break
            wanted.add(later)
    return [name for name in order if name in wanted]


def place_page(order: list[str], parents: dict[str, str | None], page: str,
               where: str, anchor: str | None) -> None:
    """Put a page the book does not have into a selection, in place.

    `order` is the selection in reading order and `parents` each file's
    parent within it. `where` is "first" (before everything), "before" or
    "after" `anchor` (its sibling; after means after everything filed
    under the anchor), or "for" (it stands in for the anchor, whose
    children become its own)."""
    if where == "first":
        order.insert(0, page)
        parents[page] = None
        return
    at = order.index(anchor)
    parents[page] = parents[anchor]
    if where == "for":
        order[at] = page
        del parents[anchor]
        for child, parent in parents.items():
            if parent == anchor:
                parents[child] = page
        return
    if where == "after":
        under = {anchor}
        at += 1
        while at < len(order) and parents[order[at]] in under:
            under.add(order[at])
            at += 1
    order.insert(at, page)


def selection_parents(files: dict[str, str],
                      order: list[str]) -> dict[str, str | None]:
    """Each selected file's nearest ancestor in the TOC that is selected
    too, None when there is none."""
    above = dict(tree_to_parents(parse_toc_tree(files.get(TOC_FILENAME) or "")))
    out: dict[str, str | None] = {}
    for name in order:
        parent = above.get(name)
        while parent is not None and parent not in order:
            parent = above.get(parent)
        out[name] = parent
    return out


def ordered_items(files: dict[str, str]) -> list[tuple[str, str]]:
    """(name, text) pairs of content files in reading order."""
    order, _ = reading_order(files)
    return [(name, files[name]) for name in order if name in files]
