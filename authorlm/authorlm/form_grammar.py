"""The pending-change forms a Doc tab or a marked file carries: how to
read them, collapse them and write them.

    <<old text>>{{new text}}        a replacement
    {{new text}}                    an insertion

Boundary insertions leave the author's comment anchored on the old span.
While a thread is pending, the canonical text is the old text, because
ratified content changes only at approval: the pull-strip unwraps `<<old>>`
and drops `{{new}}`. Observation never sees markers.

Invariant: text in, text out. Nothing here reads a file or the database or
imports from this package, so any layer may use it. The thread records
these forms belong to live in `threads`.
"""

from __future__ import annotations

import re

# The reserved pending-change grammar in a Doc tab:
#   replace:   <<old>>{{new}}   — old struck through, new in green
#   insertion: {{new}}          — new text with no old half (critique
#                                 passes propose new paragraphs this way)
# Both resolve the same way: the author may edit the {{new}} half; the
# local file keeps the OLD text (nothing, for an insertion) until resolve.
#
# The old half's strike is any run of `~~`, not one pair: the writer
# strikes `<<old>>`, and an author who strikes it again by hand (typed
# tildes, which the export gives back) leaves `~~~~<<old>>~~~~{{new}}`.
# Read with one optional pair, that was no form at all: the green half
# landed with its markers and the thread was declined (it-9844aefae138).
#
# Neither half may run into another form: a new half never holds `<<`
# or `{{`, an old half never `<<`. Unbounded, a form that lost its closing `}}` in the Doc reached
# the NEXT form's closer, and everything between collapsed out of the
# pull (discernment.md: a paragraph between two footnotes
# vanished and the pull reported a false conflict). A new half may still
# span a blank line (a replacement that splits a paragraph in two, F21).
_IN_FORM = r"(?:(?!<<|\{\{).)*?"
_IN_OLD = r"(?:(?!<<).)*?"      # an old half may quote author braces
PENDING = re.compile(
    r"(?:~~)*<<(?P<old>" + _IN_OLD + r")>>(?:~~)*"
    r"\{\{(?P<new>" + _IN_FORM + r")\}\}",
    re.DOTALL)
INSERTION = re.compile(r"(?<![>}])\{\{(?P<new>" + _IN_FORM
                       + r")\}\}", re.DOTALL)
_ANY_MARKER = re.compile(r"<<|>>|\{\{|\}\}")
# The markdown export closes and reopens strikethrough at every hard line
# break inside a struck span, so a verse stanza's old half comes back as
# `~~line one,~~\ ~~line two~~` (found on the first lens push on a
# verse file). The fragments are the exporter's, not the record's.
_STRIKE_AT_BREAK = re.compile(r"~~(\\\n|  \n)~~")


def _unstrike(old: str) -> str:
    return _STRIKE_AT_BREAK.sub(r"\1", old)


# The green half of a proposed CUT. An emptied green half declines, so a cut
# needs words of its own; accepting it takes them out with the old text
# (`take_out_cuts`). It is never left in a file.
CUT_MARK = "\u2702 cut"
_CUT = re.compile(r"(?P<before>[ \t]*)(?P<em>[*_]{0,3})" + CUT_MARK
                  + r"(?P=em)(?P<after>[ \t]*)(?P<next>.?)")
_BARE_LINE = re.compile(r"[ \t]*(?:#{1,6}|[-*+]|\d+[.)])?[ \t*_]*")


def _joined(m: re.Match) -> str:
    """What stands where a cut stood inside a line: one space when it had
    one on both sides, none before punctuation or a closing mark."""
    space = m["before"] and m["after"] and m["next"] not in ".,;:!?*_"
    return (" " if space else "" if m["next"] in ".,;:!?*_"
            else m["before"]) + m["next"]


def take_out_cuts(text: str) -> str:
    """`text` with every accepted cut's mark gone. A line left with only its
    list number, bullet or heading marks goes too, and a paragraph left
    empty goes with its blank line."""
    if CUT_MARK not in text:
        return text
    out: list[str] = []
    for line in text.split("\n"):
        if CUT_MARK not in line:
            if not (line == "" and out and out[-1] == "\0"):
                out.append(line)
            continue
        rest = _CUT.sub(_joined, line)      # with the emphasis it empties
        if _BARE_LINE.fullmatch(rest):
            # The blank line after it goes only when one stands before it:
            # an item cut from the middle of a list keeps the list whole.
            if not out or out[-1] == "":
                out.append("\0")
            continue
        out.append(rest.rstrip())
    final = "\n".join(line for line in out if line != "\0")
    return final.rstrip("\n") + "\n" if text.endswith("\n") else final


_RESERVED_MARKERS = ("<<", ">>", "{{", "}}")


def assert_no_pending_markers(old: str, new: str) -> None:
    """Reject proposal text that would break the <<old>>{{new}} grammar.
    Non-greedy parsers and find('}}') close at the first delimiter, so a
    new half containing `}}` (e.g. nested braces) truncates the span and
    corrupts both pull-strip and approve."""
    for label, part in (("old", old), ("new", new)):
        for marker in _RESERVED_MARKERS:
            if marker in part:
                raise ValueError(
                    f"proposal {label} text cannot contain {marker!r} "
                    "(reserved by the pending-change grammar)")


def render_pending(old: str, new: str) -> str:
    """The pending form for a span. An empty `old` renders the insertion
    form ({{new}} only) — the critique pass's new-paragraph proposals."""
    assert_no_pending_markers(old, new)
    if old == "":
        return render_insertion(new)
    return f"<<{old}>>{{{{{new}}}}}"


def render_insertion(new: str) -> str:
    # The insertion form is the same reserved grammar, and the critique
    # pass reaches it directly — guarding only render_pending would leave
    # the new-paragraph path unchecked.
    assert_no_pending_markers("", new)
    return f"{{{{{new}}}}}"


# Critique insertions are paragraph forms (compose joins with blank
# lines; head inserts sit at the start of the marked text). Inline
# `{{…}}` is author prose once a manuscript has been pushed into a tab.
# Their new half is bounded like every form's (`_IN_FORM`): one that lost
# its `}}` stops short of the next form and stays in the text, where
# `_UNCLOSED_INSERTION` finds it (#331).
_INSERTION_PARA = re.compile(
    r"\n\s*\n(?<![>}])\{\{(?P<new>" + _IN_FORM + r")\}\}(?=\s*\n|\Z)",
    re.DOTALL)
# Start-of-text insertions include the following blank-line separator
# so dropping them leaves no leading `\n\n` residue (compose may stack
# several head inserts before the first live paragraph).
_INSERTION_START = re.compile(
    r"\A\s*\{\{(?P<new>" + _IN_FORM + r")\}\}(?:(?:\s*\n)+|\Z)",
    re.DOTALL)
# A paragraph-opening `{{` with no `}}` before the next form or the end:
# an insertion that lost its closer. Author braces close.
_UNCLOSED_INSERTION = re.compile(
    r"(?:\A|\n\s*\n)\s*\{\{(?:(?!<<|\{\{|\}\}).)*(?:\Z|(?=<<|\{\{))",
    re.DOTALL)
# TeX math spans: `$$…$$` display (own line or not) and `$…$` inline.
# Set notation inside them (`{{-q,+q},{-q-p,+q+p}}`) is the author's and
# is never a form, whatever line it sits on. Display first so `$$` is
# never read as an empty inline span.
_MATH_SPAN = re.compile(r"\$\$.+?\$\$|(?<!\$)\$(?!\$)[^$\n]+?\$(?!\$)",
                        re.DOTALL)


def math_spans(text: str) -> list[tuple[int, int]]:
    """(start, end) of every TeX math span in `text`, in order."""
    return [(m.start(), m.end()) for m in _MATH_SPAN.finditer(text)]


def in_math(text: str, pos: int,
            spans: list[tuple[int, int]] | None = None) -> bool:
    """True when `pos` lies inside a `$…$` or `$$…$$` span."""
    if spans is None:
        spans = math_spans(text)
    return any(s <= pos < e for s, e in spans)

_REPLACE_MARKER = re.compile(r"<<|>>")


def _collapse(text: str, keep: str) -> str:
    """Resolve every pending form to one half. Replaces first (their
    {{new}} halves are consumed by the PENDING match), then
    paragraph-scoped insertions only.

    Bare inline `{{…}}` is left alone. Author prose (`{{title}}`, set
    notation, TeX grouping) reaches Doc tabs through `doc push`, and the
    older bare-INSERTION collapse deleted it on every pull/reconcile —
    silently, because local still matched `pushed_hash` while the
    stripped tab looked like a Doc-only edit."""
    text = PENDING.sub(lambda m: m.group(keep), text)
    if keep == "old":
        while True:
            nxt = _INSERTION_START.sub("", text, count=1)
            if nxt == text:
                break
            text = nxt
        spans = math_spans(text)
        return _INSERTION_PARA.sub(
            lambda m: m.group(0) if in_math(text, m.start("new"), spans)
            else "", text)
    while True:
        m = _INSERTION_START.match(text)
        if not m:
            break
        # Keep a blank-line separator when more content follows so the
        # unwrapped insertion stays its own paragraph.
        rest = text[m.end():]
        text = m.group("new") + ("\n\n" + rest if rest else "")
    spans = math_spans(text)
    return _INSERTION_PARA.sub(
        lambda m: m.group(0) if in_math(text, m.start("new"), spans)
        else "\n\n" + m.group("new"), text)


def strip_pending(text: str) -> tuple[str, list[str]]:
    """Canonical text from a Doc tab: replace forms collapse to their
    OLD half; critique paragraph insertions vanish; author `{{…}}`
    prose is left intact. Returns (canonical, warnings).

    Stray `<<` / `>>` surviving the collapse are warned about rather
    than guessed at. Surviving `{{` / `}}` are not warned about — they
    are ordinary manuscript content once the tab holds a pushed essay."""
    stripped = _collapse(text, "old")
    warnings = []
    if _REPLACE_MARKER.search(stripped):
        warnings.append(
            "stray or unbalanced pending-change markers (<<, >>) "
            "— left untouched; fix in the Doc or ask in chat")
    return stripped, warnings


def has_broken_forms(text: str) -> bool:
    """True when `text` (already through `strip_pending`) still holds a
    form that lost a marker: a stray `<<` or `>>`, or a paragraph
    insertion whose `{{` never closes. Math is never a form."""
    if _REPLACE_MARKER.search(text):
        return True
    spans = math_spans(text)
    return any(not in_math(text, text.index("{{", m.start()), spans)
               for m in _UNCLOSED_INSERTION.finditer(text))


def form_remnants(text: str, news) -> list[tuple[int, str]]:
    """Where `text` carries the `}}` a hand-resolved form left behind:
    the author deleted `<<old>>{{` in the Doc and kept the new half with
    its closing braces (it-459f2c04ef77). `news` are the new halves of
    the file's OWN forms (its thread rows); a `}}` counts only when it
    directly follows one of them and that half is not itself opened by
    `{{` — any other `}}` is the author's prose and is not touched.
    Returns (offset of the `}}`, the half it closes), in text order."""
    found: dict[int, str] = {}
    for new in sorted({n for n in news if n}, key=len, reverse=True):
        at = text.find(new + "}}")
        while at >= 0:
            close = at + len(new)
            # A `}}` that closes an open `{{` (one opened after the last
            # `}}` before it) is a form's closer, not a remnant, whatever
            # new half happens to end just before it: an old thread's new
            # half of "." took the closer off every form ending in a full
            # stop (discernment.md).
            opened = text.rfind("{{", 0, close) > text.rfind(
                "}}", 0, close)
            if (text[max(0, at - 2):at] != "{{" and not opened
                    and close not in found):
                found[close] = new
            at = text.find(new + "}}", at + 1)
    return sorted(found.items())


def strip_form_remnants(text: str, news) -> tuple[str, list[str]]:
    """`text` without the `}}` remnants `form_remnants` finds. Returns
    (text, the new halves whose remnant was taken out)."""
    spots = form_remnants(text, news)
    for close, _ in reversed(spots):
        text = text[:close] + text[close + 2:]
    return text, [new for _, new in spots]


def strip_replacements(text: str) -> tuple[str, list[str]]:
    """`strip_pending` narrowed to the REPLACE form alone.

    The canonicalizer for LOCAL files, and it is deliberately not
    `strip_pending`.

    Local observation must never run the Doc insertion strip: a filter
    never stages an insertion, and `{{title}}` / `{{a, b}}` / Handlebars
    samples in an essay ABOUT templating are the author's own prose.
    Running a broad insertion collapse over local files deleted every
    one of them from what the system observes — silently, with no
    warning, because once they were gone there was nothing left to warn
    about.

    Doc pull/reconcile uses `strip_pending`, which still drops
    paragraph-scoped critique insertions but now leaves inline author
    braces alone for the same reason (they arrive in the tab via push).

    So: only `<<old>>{{new}}` collapses here, and only to its old half.
    Stray `<<` or `>>` surviving the collapse is an unbalanced replace
    form and is warned about rather than guessed at. A surviving `{{` or
    `}}` is NOT warned about: it is not this grammar's business, and a
    warning on every templating example would be noise that trained the
    author to ignore the warnings that matter."""
    stripped = PENDING.sub(lambda m: m.group("old"), text)
    warnings = []
    if _REPLACE_MARKER.search(stripped):
        warnings.append(
            "stray or unbalanced pending-change markers (<<, >>) — left "
            "untouched; settle them in the file or ask in chat")
    return stripped, warnings


def has_replacement(text: str) -> bool:
    """True when the text carries a `<<old>>{{new}}` form.

    The predicate `staging.is_marked` is built on, and narrow for the same
    reason `strip_replacements` is: a file containing `{{title}}` is not
    mid-settle, and treating it as such stopped its Doc push forever with
    a message about a resolve that does not exist."""
    return PENDING.search(text) is not None


def approved_text(text: str) -> str:
    """What a tab's text becomes when every pending form is approved —
    used by the cleanup path and by equivalence checks."""
    return _collapse(text, "new")


def own_line_form(text: str, start: int, end: int) -> bool:
    """True when text[start:end] is the whole of the line(s) it sits on.

    Critique / judgment / footnote-definition insertions are planted as
    their own line (compose joins with blank lines; the Doc writer puts
    each definition on its own line after the last paragraph). Inline
    author prose (`{{title}}`, set notation `{{a, b}}`, TeX grouping)
    never has that shape — those braces share a line with surrounding
    words.

    Narrower than blank-line paragraph isolation: two footnote defs
    stacked with a single newline between them (the Docs export shape)
    each pass this test and fail a `\n\n`-bounded "alone in paragraph"
    check. Outside-caller resolve already used this rule; keep it here
    so every consumer of `pending_forms` agrees.

    Braces inside a TeX math span (`$…$`, `$$…$$`) are never a form,
    own line or not: a display block whose set notation sits on its
    own line between `$$` fences is the realistic case."""
    if in_math(text, start):
        return False
    line_start = text.rfind("\n", 0, start) + 1
    line_end = text.find("\n", end)
    if line_end == -1:
        line_end = len(text)
    return (not text[line_start:start].strip()
            and not text[end:line_end].strip())


def pending_forms(text: str) -> list[dict]:
    """Every pending form in a tab, in document order: {kind, old, new,
    start, end}. The resolve verb reads the author's post-edits from the
    {{new}} halves here.

    Insertions are own-line forms only. The broad INSERTION regex also
    matches inline author `{{…}}` that rode to the tab on push; treating
    those as inserts let `final_text_from_marked` FIFO-steal them, strip
    the braces from prose, and collapse the real planted insertion to
    empty (silent manuscript corruption on critique / findings /
    directive resolve). `strip_pending` already left inline braces alone
    (#72); this list must agree."""
    found = []
    for m in PENDING.finditer(text):
        found.append({"kind": "replace", "old": _unstrike(m.group("old")),
                      "new": m.group("new"), "start": m.start(),
                      "end": m.end()})
    consumed = [(f["start"], f["end"]) for f in found]
    for m in INSERTION.finditer(text):
        if any(s <= m.start() < e for s, e in consumed):
            continue
        if not own_line_form(text, m.start(), m.end()):
            continue
        found.append({"kind": "insert", "old": "", "new": m.group("new"),
                      "start": m.start(), "end": m.end()})
    return sorted(found, key=lambda f: f["start"])
