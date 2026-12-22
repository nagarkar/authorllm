"""The Lint view of the Filters page (`lint_page.dispatch`, reached as the
`lint.*` methods of `/api/runs`): run lint on chosen tabs, apply the
mechanical fixes in bulk, rule on the rest one by one, and undo.

Invariant: lint itself writes nothing and calls no model (proof.py,
lint.py). This page writes only on the author's click, and only in four
places: the chapter file (and its Doc tab, through the guarded push), the
manuscript's accepted-words file (`changes.lint_accept`), its ignore list
(`IGNORE_FILE`), and the `lint_changes` log. A fix never becomes a form:
it goes straight into the text.

Decisions:
- Lint fixes the author accepts here go directly into the text and the
  Doc, spelling corrections included; no form is staged for them. Why:
  the owner's words (2026-11-25): "Lint output should be reviewed in the
  UI if possible (e.g. accepting spelling corrections) or just fixed
  (e.g. quote style) directly in the doc by clicking an 'apply' button."
  It extends his punctuation exception of 2026-11-11 ("a punctuation fix
  or a ratified punctuation preference ... is applied directly even after
  the first draft, then pushed"). (owner) Enforced by:
  tests/test_lint_page.py::apply_goes_into_the_text_not_a_form.
- Bulk is for mechanical standardization only, one click per rule (per
  tab or across the chosen tabs) after a count and five before/after
  pairs: straight to curly quote marks (or the reverse, as the style law
  sets), dashes to the house form (`dash-form`: a hyphen or double
  hyphen typed for a dash, a spaced en dash, an em dash spaced against a
  closed form), tracking tags taken out of links, and a spelling variant
  PER WORD. Spelling, unbalanced quote marks, doubled words, footnotes,
  banned words, em-dash stacks and the style checks are ruled one by
  one. Why: the owner (2026-11-25): "I don't want to review each quote
  change or other formatting standardization one at a time; it has to be
  bulk. Bulk is not possible for spellings and things like 'unbalanced
  quotes'; I have to rule on it one by one." (owner) Enforced by:
  tests/test_lint_page.py::the_actions_follow_the_rule.
- Em-dash warnings get a count and nothing else: whether a dash's aside
  is expendable is a reader's judgment, which a chat session makes. Why:
  the owner (2026-11-25): "in the UI, we don't have the chat session
  connected, so those warnings will be ignored and that's ok." (owner)
- Every finding says where it is: its section heading, its line and its
  paragraph, the quoted words marked on the page. The same view is the
  Workflows page's lint step, scoped to the instance's essay. Why: the
  owner (2026-11-28): "I ran lint and it gave me a list of errors, but it
  doesn't tell me where the errors exist or any way to approve each one
  or each change or take any action on each change." Enforced by:
  tests/test_lint_page.py::findings_are_placed_and_omit_is_left_alone,
  tests/test_workflow_page.py::test_lint_step_embeds_the_lint_view.
- An `[Omit: all] … [/Omit]` region never reaches the book, so lint does
  not read it and no fix here touches it (`export.published_text`, its
  places kept so lines and offsets hold). Enforced by:
  tests/test_book_lint_proof.py::OmitTests.
- One tab, one road: every accepted fix for a tab is applied in one
  pull, edit, guarded push. On the page the file is written at the click
  and that road runs in the background (see "the Doc, in the
  background" below). A tab linked to the Doc is read three ways
  first; changed on both sides, or holding an older text of the file, or
  a push the guard stops, and NOTHING is applied to that tab (the file is
  put back as it was). Enforced by:
  tests/test_lint_page.py::a_guard_applies_nothing_for_the_tab.
- One by one, each Apply ("Apply", a spelling's word, "Delete one")
  writes the file and the `lint_changes` log at once, and nothing waits
  in the browser. The tab's Doc side waits until the tab's last
  one-by-one finding is ruled (applied, marked legitimate, or its word
  accepted; Skip is not a ruling), then the page sends one `push`, the
  same guarded road. Until then the page says how many fixes the file is
  ahead of its tab, with "Push to the Doc now". Before the first such
  write the tab is read three ways: edits only the Doc has are pulled
  first; a tab changed on both sides stops it with nothing written.
  Undo is per applied fix, from the log. Bulk fixes keep their preview
  and confirm and go to the Doc at once. Why: the owner (2026-11-28),
  after applying six fixes that only sat in a queue: "I think when the
  last fix is either applied or rejected, um, then you can do a doc
  pull, push, or reconciliation at that point. But I think we should
  save the changes I make when I hit apply to individual lint findings,
  because I don't want to lose that information if I reload the page."
  Enforced by:
  tests/test_lint_page.py::one_by_one_writes_now_and_pushes_once,
  tests/test_lint_page.py::doc_edits_come_down_before_the_first_write.
- A paragraph edit lands on the paragraph as it is now: when its old
  text is not in the file as given, it is matched with quote marks, dash
  forms and spacing folded (a whole paragraph only), and the new text
  gets the house quote marks and dash. Two edits of one paragraph in one
  apply go in order; made on the same text, the later one is kept;
  otherwise the second comes back with both texts for the author to
  choose. Why: the owner's queued paragraph edits failed after a bulk
  quote-style fix on the same paragraphs (2026-11-28). Enforced by:
  tests/test_lint_page.py::paragraph_edits_survive_bulk_fixes.
- A pending form in the tab: the push cannot go while forms are out, so
  the forms are withdrawn and restaged with the fix carried into their
  old and new texts (the skill's stale-form road: decline, merge, fix,
  push, `revise stage`). That is done only when it is safe: every form
  in the tab is an outside caller's (`revise stage`), none is ruled on
  the Merge page or edited in the Doc, and each fix inside a form's old
  text is a mechanical or word fix that lies wholly inside it. Anything
  else leaves the fix unapplied, "blocked by a pending form", with the
  form's origin. Enforced by:
  tests/test_lint_page.py::a_fix_inside_a_pending_form_is_restaged.

Terms:
- **fix**: one accepted change as the page sends it: `curl` (quote marks
  to the file's style), `dash` (dashes to the file's form), `untrack` (tracking tags out of the links),
  `word` (every use of one word in the file to another), or `paragraph`
  (one paragraph's text replaced, for an inline edit).
- **ignore list**: `<manuscript>/_lint/ignored-findings.tsv`, the
  findings the author marked as a legitimate use; lint on this page
  leaves them out. One per line: id, rule, file, the words quoted.
- **lint change**: one paragraph a fix changed, logged in `lint_changes`
  with its text before and after; Undo puts the before back through the
  same road.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl

from . import api, changes, gdocs, proof, structure
from .db import Database, ko_fields, now_iso
from .export import published_text

IGNORE_FILE = "_lint/ignored-findings.tsv"
_IGNORE_HEADER = (
    "# Lint findings marked as a legitimate use on the Filters page's Lint\n"
    "# view; lint there leaves them out. One per line, tab-separated: id,\n"
    "# rule, file, the words quoted. Delete a line to see it again.\n")

# How each rule is acted on. The page shows the rare, one-by-one rules
# first and the bulk ones after them (owner's ask of 2026-11-25).
ONE_BY_ONE = ("spelling", "doubled-word", "unbalanced-quotes", "footnote",
              "banned-word", "em-dash-stack")
STYLE_ONE_BY_ONE = ("what-opener", "this-not-that", "term-in-definition",
                    "long-sentence", "reading-grade", "overlap",
                    "redefinition", "italic-term")
BULK = ("spelling-variant", "quote-style", "dash-form", "link-tracking")
COUNT_ONLY = ("em-dash",)
ORDER = ONE_BY_ONE + STYLE_ONE_BY_ONE + BULK + COUNT_ONLY
FIX_KINDS = ("curl", "dash", "untrack", "word", "paragraph")
PREVIEW_PAIRS = 5


def _toc(manuscript: dict) -> str:
    """toc.toml's text, or "" (for the owner-edits flag)."""
    path = Path(manuscript["path"]) / structure.TOC_FILENAME
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return ""


def _flat(text: str) -> str:
    return " ".join((text or "").split())


def _page_rule(row: dict) -> str:
    """The page's rule for a lint row: quote-style splits in two, the
    mixed style (bulk) and an unbalanced mark (one by one)."""
    if row["code"] == "quote-style" and row.get("ref") == "unbalanced":
        return "unbalanced-quotes"
    return row["code"]


def finding_id(rule: str, file: str, row: dict) -> str:
    """Stable across runs while the words are: a spelling or variant
    finding is its word in its file; the rest are their words quoted."""
    if rule in ("spelling", "spelling-variant"):
        basis = f"{rule}|{file}|{row.get('ref', '')}"
    else:
        basis = f"{rule}|{file}|{_flat(row.get('quote', ''))}|{row.get('ref', '')}"
    return hashlib.sha1(basis.encode("utf-8")).hexdigest()[:12]


# ------------------------------------------------------------ paragraphs

_PARA = re.compile(r"(?:\A|(?<=\n))[ \t]*\S[^\n]*(?:\n[ \t]*\S[^\n]*)*")


def paragraph_spans(text: str) -> list[tuple[int, int]]:
    return [(m.start(), m.end()) for m in _PARA.finditer(text)]


_HEADING = re.compile(r"^\s{0,3}(#{1,6})\s+(.+?)\s*#*\s*$")


def heading_at(text: str, line: int) -> str:
    """The section heading over 1-based `line`: the nearest heading line
    at or above it, without its marks; "" before the first heading."""
    rows = text.split("\n")[:max(line, 0)]
    for row in reversed(rows):
        m = _HEADING.match(row)
        if m:
            return m.group(2).strip()
    return ""


def paragraph_at_line(text: str, line: int) -> tuple[int, int] | None:
    """The span of the paragraph that holds 1-based `line`."""
    if line < 1:
        return None
    starts = [0] + [m.end() for m in re.finditer("\n", text)]
    if line > len(starts):
        return None
    at = starts[line - 1]
    for lo, hi in paragraph_spans(text):
        if lo <= at <= hi:
            return lo, hi
    return None


# ------------------------------------------------------------ ignore list

def ignored(root: Path) -> dict[str, str]:
    """id -> rule, from the manuscript's ignore list."""
    path = root / IGNORE_FILE
    out: dict[str, str] = {}
    if not path.is_file():
        return out
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) >= 2:
            out[parts[0].strip()] = parts[1].strip()
    return out


def ignore(root: Path, fid: str, rule: str, file: str, quote: str) -> dict:
    """Mark one finding a legitimate use, once."""
    if not re.fullmatch(r"[0-9a-f]{12}", fid or ""):
        raise ValueError("a finding id is twelve hex characters")
    path = root / IGNORE_FILE
    if fid in ignored(root):
        return {"path": str(path), "added": False}
    path.parent.mkdir(parents=True, exist_ok=True)
    head = "" if path.is_file() else _IGNORE_HEADER
    with path.open("a", encoding="utf-8") as out:
        out.write(head + "\t".join([fid, rule, file, _flat(quote)
                                    .replace("\t", " ")]) + "\n")
    return {"path": str(path), "added": True}


# ------------------------------------------------------------------ run

def _quote_target(db: Database, manuscript: dict, rel: str,
                  text: str) -> tuple[str | None, dict | None]:
    """The style a quote-style fix moves the file to, and the law that
    sets it (id and words), or None for both when the file is not mixed
    and no law speaks. With no law the file moves to the style it uses
    more, the same choice `proof.check_quote_style` makes."""
    from . import styles

    laws = styles.effective_style(db, manuscript["id"], rel)
    law = None
    for row in laws:
        if proof.quote_law([row["statement"]]):
            law = {"id": row.get("id"), "statement": row["statement"]}
            break
    style = proof.quote_law([r["statement"] for r in laws])
    if style:
        return style, law
    prose = proof.masked(text)
    straight = len(proof._STRAIGHT.findall(prose))
    curly = len(proof._CURLY.findall(prose))
    if straight and curly:
        return ("straight" if straight > curly else "curly"), None
    return None, None


def _dash_target(db: Database, manuscript: dict, rel: str) -> str | None:
    """The em dash form a style law governing `rel` sets (`closed` or
    `spaced`), or None (then closed, the house form: proof.dash_style)."""
    from . import styles

    return proof.dash_law([r["statement"] for r in styles.effective_style(
        db, manuscript["id"], rel)])


def dash_edits(text: str, law: str | None) -> list[tuple[int, int, str]]:
    """Every dash of the wrong form as the right one (proof.dash_faults)."""
    return [(lo, hi, new) for lo, hi, new, _what in
            proof.dash_faults(text, law)]


def run(db: Database, manuscript: dict, files: list[str],
        rules: list[str] | None = None) -> dict:
    """Lint the chosen tabs. Per rule: its count, how it is acted on, and
    its findings (em-dash warnings: the count only). Nothing written."""
    from . import critic

    if not files:
        raise ValueError("choose at least one tab")
    wanted = changes.lint_rules(rules or None, None,
                                default=proof.RULES + changes.LINT_CODES)
    root = Path(manuscript["path"])
    known = critic.book(manuscript)[0]
    lexicon = changes.proof_lexicon(db, manuscript)
    skip = ignored(root)
    by_rule: dict[str, list[dict]] = {}
    hidden: dict[str, int] = {}
    quote_laws: dict[str, dict] = {}
    held: dict[str, str] = {}
    toc_text = _toc(manuscript)
    for query in files:
        rel = changes.docs._resolve_relpath(manuscript, query)
        owner_only = structure.owner_edits_reason(toc_text, rel)
        if owner_only:
            # Not linted: no fix may reach it, so a finding is no use.
            held[rel] = owner_only
            continue
        text = known.get(rel)
        if text is None:
            text = (root / rel).read_text(encoding="utf-8")
        found = []
        if any(r in changes.LINT_CODES for r in wanted):
            found += critic.lint_draft(db, manuscript, rel, text,
                                       include_self=False).findings
        found += changes._proof_findings(db, manuscript, rel, text, wanted,
                                         lexicon)
        style, law = _quote_target(db, manuscript, rel,
                                   published_text(text, keep_places=True))
        if law:
            quote_laws[rel] = law
        for row in changes._rows(text, found, wanted):
            # A paragraph within the reading-grade ceiling is information
            # only (lint.check_reading_grade marks it "info"): nothing to
            # do, so no card (owner, 2026-12-11: "most of them are not
            # actionable because they just say reading grade"). Only one
            # above the ceiling (a warning) is a finding here.
            if row.get("code") == "reading-grade" and row.get("severity") == "info":
                continue
            rule = _page_rule(row)
            fid = finding_id(rule, rel, row)
            if fid in skip:
                hidden[rule] = hidden.get(rule, 0) + 1
                continue
            item = {"id": fid, "rule": rule, "file": rel, **row}
            if rule in COUNT_ONLY:
                by_rule.setdefault(rule, []).append({"id": fid})
                continue
            item.update(_actions(rule, row, text, lexicon, style))
            by_rule.setdefault(rule, []).append(item)
    groups = []
    for rule in sorted(by_rule, key=lambda r: ORDER.index(r)
                       if r in ORDER else len(ORDER)):
        items = by_rule[rule]
        group = {"rule": rule, "count": len(items),
                 "act": ("bulk" if rule in BULK else "count" if rule in
                         COUNT_ONLY else "one"),
                 "ignored": hidden.get(rule, 0),
                 "findings": [] if rule in COUNT_ONLY else items}
        if rule == "em-dash":
            from .lint import EM_DASH_LAW
            group["note"] = (
                "Each of these needs a reader's judgment (does the dash "
                "explain something inline, and could it be cut?). A chat "
                "session handles them; this page takes no action. The law: "
                + EM_DASH_LAW)
        groups.append(group)
    return {"manuscript": manuscript["name"],
            "files": [changes.docs._resolve_relpath(manuscript, f)
                      for f in files],
            "rules": wanted, "groups": groups,
            "counts": {g["rule"]: g["count"] for g in groups},
            "ignored": hidden, "quote_laws": quote_laws, "held": held,
            "ignore_file": str(root / IGNORE_FILE),
            "accepted_file": str(root / proof.ACCEPTED_FILE)}


def _actions(rule: str, row: dict, text: str, lexicon,
             style: str | None) -> dict:
    """What the page offers for one finding: the paragraph to edit, and
    the ready-made fixes."""
    out: dict[str, Any] = {}
    span = paragraph_at_line(text, row.get("line") or 0)
    if span:
        out["paragraph"] = text[span[0]:span[1]]
    # The place, for the page: the section the finding is in.
    out["heading"] = heading_at(text, row.get("line") or 0)
    # Counts and fixes read past `[Omit: all]` regions, as lint does.
    text = published_text(text, keep_places=True)
    if rule == "spelling":
        word = row.get("ref") or ""
        out["word"] = word
        out["suggestions"] = proof.suggestions(word, lexicon)
        out["uses"] = len(word_edits(text, word, word, fold=False))
    elif rule == "spelling-variant":
        word = row.get("ref") or ""
        out["word"] = word
        out["to"] = proof.other_spelling(word, lexicon.variant)
        out["uses"] = len(word_edits(text, word, word, fold=True))
    elif rule == "doubled-word" and span:
        pair = (row.get("ref") or "").split()
        if pair:
            para = text[span[0]:span[1]]
            m = re.search(rf"\b({re.escape(pair[0])})(\s+)\1\b", para,
                          re.IGNORECASE)
            if m:
                out["suggested"] = para[:m.start(2)] + para[m.end():]
    elif rule == "quote-style":
        out["style"] = style
    return out


# ----------------------------------------------------------- the fixes

def _curl_one(text: str, i: int) -> str:
    """The curly mark for the straight mark at `i`."""
    ch = text[i]
    # Emphasis marks are looked through: *"Quote."* opens after the
    # asterisk as it would after the space before it.
    j = i - 1
    while j >= 0 and text[j] in "*_":
        j -= 1
    prev = text[j] if j >= 0 else ""
    nxt = text[i + 1] if i + 1 < len(text) else ""
    opening_after = "([{—–-/“‘>"
    if ch == '"':
        return "“" if (not prev or prev.isspace() or prev in opening_after) \
            else "”"
    if prev and (prev.isalnum() or prev in ".,;:!?)]’”%"):
        return "’"
    if nxt.isdigit() or re.match(r"(?:tis|twas|em|til|cause|n)\b",
                                 text[i + 1:i + 7], re.IGNORECASE):
        return "’"                         # 'tis, '90s, rock 'n' roll
    return "‘" if nxt and not nxt.isspace() else "’"


def curl_edits(text: str, style: str | None) -> list[tuple[int, int, str]]:
    """Every quote mark of the wrong style turned to `style`, in prose
    only (code, links, math, front matter and tags left alone)."""
    if style not in ("curly", "straight"):
        return []
    prose = proof.masked(text)
    out = []
    for i, ch in enumerate(text):
        if prose[i] != ch:
            continue
        if style == "curly" and ch in "\"'":
            out.append((i, i + 1, _curl_one(text, i)))
        elif style == "straight" and ch in "“”‘’":
            out.append((i, i + 1, '"' if ch in "“”" else "'"))
    return out


def untrack_edits(text: str) -> list[tuple[int, int, str]]:
    """Each link with tracking tags, without them (the rest of its query,
    its order and its fragment kept)."""
    out = []
    for m in proof._LINK.finditer(text):
        url = m.group(0).rstrip(".,;:!?)'’”")
        if url.count("(") < url.count(")"):
            url = url.rstrip(")")
        base, hash_, fragment = url.partition("#")
        head, q, query = base.partition("?")
        if not q:
            continue
        kept = []
        for part in query.split("&"):
            name = parse_qsl(part, keep_blank_values=True)
            key = (name[0][0] if name else part.split("=", 1)[0]).lower()
            if key in proof.TRACKING_PARAMS or key.startswith(
                    proof._TRACKING_PREFIXES):
                continue
            kept.append(part)
        if len(kept) == len(query.split("&")):
            continue
        new = head + ("?" + "&".join(kept) if kept else "") + hash_ + fragment
        out.append((m.start(), m.start() + len(url), new))
    return out


def _cased(match: str, to: str) -> str:
    if match.isupper() and len(match) > 1:
        return to.upper()
    if match[:1].isupper():
        return to[:1].upper() + to[1:]
    return to


def word_edits(text: str, word: str, to: str,
               fold: bool) -> list[tuple[int, int, str]]:
    """Every use of `word` in prose (italics left alone, as the checks
    leave them) as `to`. `fold` matches any case and keeps the match's
    capitals (a variant: Colour -> Color); else the exact word."""
    if not word:
        return []
    prose = proof.masked(text, italics=True)
    pattern = re.compile(rf"(?<![\w'’-]){re.escape(word)}(?![\w-])",
                         re.IGNORECASE if fold else 0)
    return [(m.start(), m.end(), _cased(m.group(0), to) if fold else to)
            for m in pattern.finditer(prose)]


# A paragraph as lint saw it may have lost its exact form since: a bulk
# fix curled its quote marks or set its dashes, or its spacing changed.
# Matched under this folding, the edit still lands (the owner's live case
# of 2026-11-28: paragraph edits queued, then quote-style applied on the
# same paragraphs, and the edits failed "the words are no longer in the
# file as lint found them").
_FOLD = re.compile(r"(?P<dash>\s*(?:—|–|--|(?<=\s)-(?=\s))\s*)|(?P<ws>\s+)"
                   r"|(?P<dq>[“”\"])|(?P<sq>[‘’'])|(?P<ch>.)", re.S)
_FOLDED = {"dash": "—", "ws": " ", "dq": '"', "sq": "'"}


def folded(text: str) -> tuple[str, list[tuple[int, int]]]:
    """`text` with quote marks straight, every dash form one dash and
    spacing one space, and each folded character's span in `text`."""
    chars, spans = [], []
    for m in _FOLD.finditer(text):
        kind = m.lastgroup or "ch"
        chars.append(_FOLDED.get(kind, m.group(0)))
        spans.append((m.start(), m.end()))
    return "".join(chars), spans


def same_paragraph(a: str, b: str) -> bool:
    """The same words, quote marks, dash forms and spacing aside."""
    return folded(a.strip())[0] == folded(b.strip())[0]


def paragraph_edits(text: str, old: str, new: str, line: int = 0,
                    house=None) -> list[tuple[int, int, str]]:
    """One paragraph's text replaced: the use of `old` nearest `line`.
    When `old` is not in the text as given, it is matched folded
    (`folded`), and the new text then gets the house quote marks and
    dashes (`house`, the bulk fixers' own transform)."""
    if not old.strip():
        raise ValueError("the paragraph to change is empty")
    if not new.strip():
        raise ValueError("the new text is empty; to delete a paragraph, "
                         "do it in the Doc")
    # The new text may be more than one paragraph: splitting a paragraph
    # is an ordinary edit (owner, 2026-11-28, whose rewrite of a long
    # paragraph would not apply: "I'm not able to apply this form").
    starts = [0] + [m.end() for m in re.finditer("\n", text)]
    want = starts[min(max(line, 1), len(starts)) - 1]
    hits = [(m.start(), m.start() + len(old))
            for m in re.finditer(re.escape(old), text)]
    new = new.strip()
    if not hits:
        flat, spans = folded(text)
        key = folded(old.strip())[0].strip()
        if not key:
            return []
        at = flat.find(key)
        # Folded, only a whole paragraph matches: a stale text that is a
        # part of one (a mark since added at its end) is not the paragraph.
        whole = set()
        for p_lo, p_hi in paragraph_spans(text):
            seg = text[p_lo:p_hi]
            whole.add((p_lo + len(seg) - len(seg.lstrip()),
                       p_hi - (len(seg) - len(seg.rstrip()))))
        while at >= 0:
            lo, hi = spans[at][0], spans[at + len(key) - 1][1]
            while lo < hi and text[lo].isspace():
                lo += 1
            while hi > lo and text[hi - 1].isspace():
                hi -= 1
            if (lo, hi) in whole or (lo, hi) == (0, len(text)):
                hits.append((lo, hi))
            at = flat.find(key, at + 1)
        if not hits:
            return []
        if house:
            new = house(new)
    lo, hi = min(hits, key=lambda h: abs(h[0] - want))
    return [(lo, hi, new)]


def apply_edits(text: str, edits: list[tuple[int, int, str]]) -> str:
    out, at = [], 0
    for lo, hi, new in sorted(edits):
        out.append(text[at:lo])
        out.append(new)
        at = hi
    out.append(text[at:])
    return "".join(out)


def _map(edits: list[tuple[int, int, str]], at: int) -> int:
    """Offset `at` of the old text in the new one (edits before it)."""
    delta = 0
    for lo, hi, new in edits:
        if hi <= at:
            delta += len(new) - (hi - lo)
    return at + delta


def edits_for(fix: dict, text: str, db: Database, manuscript: dict,
              rel: str) -> list[tuple[int, int, str]]:
    kind = fix.get("kind")
    if kind != "paragraph":
        # A bulk or word fix leaves `[Omit: all]` regions as they are:
        # they never reach the book, and lint does not read them. Same
        # length, so the offsets hold in the file's own text.
        text = published_text(text, keep_places=True)
    if kind == "curl":
        style, _law = _quote_target(db, manuscript, rel, text)
        return curl_edits(text, style)
    if kind == "dash":
        return dash_edits(text, _dash_target(db, manuscript, rel))
    if kind == "untrack":
        return untrack_edits(text)
    if kind == "word":
        to = str(fix.get("to") or "").strip()
        if not to or re.search(r"\s", to) and fix.get("rule") != "spelling":
            raise ValueError("a word fix needs the new word")
        if "\n" in to:
            raise ValueError("the new word is on one line")
        return word_edits(text, str(fix.get("word") or ""), to,
                          fold=fix.get("rule") == "spelling-variant")
    if kind == "paragraph":
        return paragraph_edits(text, str(fix.get("old") or ""),
                               str(fix.get("new") or ""),
                               int(fix.get("line") or 0),
                               house=house_forms(db, manuscript, rel, text))
    raise ValueError(f"a fix is one of {', '.join(FIX_KINDS)}, not {kind!r}")


def house_forms(db: Database, manuscript: dict, rel: str, file_text: str):
    """The file's quote marks and dash form, as a function on any text:
    what the quote-style and dash-form bulk fixes would do to it."""
    style, _law = _quote_target(db, manuscript, rel, file_text)
    law = _dash_target(db, manuscript, rel) or proof.dash_style(file_text)

    def fix(t: str) -> str:
        t = apply_edits(t, curl_edits(t, style))
        return apply_edits(t, dash_edits(t, law))
    return fix


def string_transform(fix: dict, db: Database, manuscript: dict, rel: str,
                     file_text: str):
    """The fix as a function on any text (a form's new words), or None
    when it has none (an inline paragraph edit)."""
    kind = fix.get("kind")
    if kind == "curl":
        style, _law = _quote_target(db, manuscript, rel, file_text)
        return lambda t: apply_edits(t, curl_edits(t, style))
    if kind == "dash":
        law = _dash_target(db, manuscript, rel) or proof.dash_style(file_text)
        return lambda t: apply_edits(t, dash_edits(t, law))
    if kind == "untrack":
        return lambda t: apply_edits(t, untrack_edits(t))
    if kind == "word":
        word, to = str(fix.get("word") or ""), str(fix.get("to") or "")
        fold = fix.get("rule") == "spelling-variant"
        return lambda t: apply_edits(t, word_edits(t, word, to, fold))
    return None


def changed_paragraphs(text: str, edits: list[tuple[int, int, str]]
                       ) -> list[dict]:
    """{line, before, after} for each paragraph the edits touch."""
    edits = sorted(edits)
    new_text = apply_edits(text, edits)
    out = []
    for lo, hi in paragraph_spans(text):
        if not any(lo <= e[0] < hi or (e[0] == e[1] == hi) or
                   (e[0] < lo < e[1]) for e in edits):
            continue
        # An edit that ends at the paragraph's end belongs to it, so the
        # end maps past it.
        a, b = _map(edits, lo), _map(edits, hi)
        out.append({"line": text.count("\n", 0, lo) + 1,
                    "before": text[lo:hi], "after": new_text[a:b]})
    return out


def preview(db: Database, manuscript: dict, fixes: list[dict]) -> dict:
    """What a set of fixes would change, nothing written: the count of
    changes per tab, and the first `PREVIEW_PAIRS` changed paragraphs as
    word segments (what goes, what comes)."""
    root = Path(manuscript["path"])
    total, pairs, per_file = 0, [], {}
    for fix in fixes:
        rel = changes.docs._resolve_relpath(manuscript, str(fix["file"]))
        text = (root / rel).read_text(encoding="utf-8")
        edits = edits_for(fix, text, db, manuscript, rel)
        total += len(edits)
        per_file[rel] = per_file.get(rel, 0) + len(edits)
        if len(pairs) < PREVIEW_PAIRS:
            for row in changed_paragraphs(text, edits):
                if len(pairs) >= PREVIEW_PAIRS:
                    break
                pairs.append({"file": rel, "line": row["line"],
                              "heading": heading_at(text, row["line"]),
                              "segments": word_diff(row["before"],
                                                    row["after"])})
    return {"count": total, "files": per_file, "pairs": pairs}


def word_diff(before: str, after: str) -> list[dict]:
    """The paragraph as word segments (equal, delete, insert), the Merge
    forms page's own diff, so a changed apostrophe shows where it is."""
    from .forms_page import word_diff as diff
    return diff(before, after)


# ---------------------------------------------------------- the road

def _forms(db: Database, manuscript: dict, rel: str) -> list[dict]:
    return [dict(r) for r in db.all(
        "SELECT * FROM doc_threads WHERE manuscript_id = ? AND file = ? "
        "AND state = 'written' ORDER BY created_at, id",
        (manuscript["id"], rel))]


def _origin_name(thread: dict) -> str:
    meta = json.loads(thread.get("metadata") or "{}")
    if thread["origin_type"] == api.EXTERNAL_ORIGIN:
        return meta.get("origin") or "an outside caller"
    if thread["origin_type"] == api.LENS_ORIGIN:
        return "lens " + (thread.get("origin_id") or "").split(":", 1)[0] \
            .split("@", 1)[0]
    if thread["origin_type"] == api.FILTER_ORIGIN:
        return "a filter run"
    return thread["origin_type"]


def _form_span(text: str, thread: dict) -> tuple[int, int] | None:
    """Where a replacement form's old words sit in the file."""
    old = thread.get("proposed_old") or ""
    if not old:
        return None
    hits = [m.start() for m in re.finditer(re.escape(old), text)]
    if len(hits) == 1:
        return hits[0], hits[0] + len(old)
    meta = json.loads(thread.get("metadata") or "{}")
    anchor = meta.get("anchor_paragraph")
    spans = [s for s in paragraph_spans(text)]
    if isinstance(anchor, int) and 1 <= anchor <= len(spans):
        lo, hi = spans[anchor - 1]
        for h in hits:
            if lo <= h < hi:
                return h, h + len(old)
    return (hits[0], hits[0] + len(old)) if hits else (-1, -1)


def _write(path: Path, text: str) -> None:
    tmp = path.with_name(f".{path.name}.lint")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _collect(db: Database, manuscript: dict, config: dict) -> None:
    from .sessions import NO_EPISODE

    with contextlib.redirect_stdout(io.StringIO()):
        api.collect(db, manuscript, config or {}, source="lint-page",
                    episode=NO_EPISODE)


def _doc_first(db: Database, manuscript: dict, rel: str, service,
               docs_service, config: dict | None = None
               ) -> tuple[str | None, str | None]:
    """The tab's Doc side before this page writes its file: read three
    ways; edits only the Doc has are pulled first (unless forms are out,
    which the forms road carries). Returns (why nothing may be written,
    or None; the warning to show, or None). Never writes over the Doc:
    a tab changed on both sides, one holding an older text of the file,
    or one that lost most of its words stops it."""
    from . import forms_page

    try:
        view = gdocs.doc_three_way(db, manuscript, rel, service,
                                   docs_service)
    except Exception as err:  # noqa: BLE001 — Google's errors, said
        return f"the tab could not be read: {err}", None
    if view["state"] == "conflict":
        return ("the file and its tab both changed since the last push; "
                "settle that under Conflicts on Merge forms first"), None
    if view["state"] != "doc_ahead" or _forms(db, manuscript, rel):
        return None, None
    version = forms_page.older_version_of(db, manuscript, rel,
                                          view["doc"], view["local"])
    if version is not None:
        return (f"the tab holds an older text of the file (version "
                f"{version}); pulling it would undo what the file "
                f"gained since. Run 'authorlm doc diff {rel}'"), None
    # A tab that lost most of the file's words is never pulled from here:
    # an emptied or half-pasted tab would empty the file (seen in the
    # sandbox check of 2026-11-25).
    doc_words = len((view.get("doc") or "").split())
    local_words = len((view.get("local") or "").split())
    if local_words and doc_words < local_words // 2:
        return (f"the tab holds far less than the file ({doc_words} "
                f"words against {local_words}); nothing was pulled. "
                f"Look at it with 'authorlm doc diff {rel}'"), None
    report = gdocs.pull_doc(db, manuscript, rel, service=service,
                            docs_service=docs_service)
    if rel in report.get("conflicts", []) or rel in report.get(
            "missing", []):
        return "the pull did not come down cleanly", None
    _collect(db, manuscript, config or {})
    return None, f"{rel} was edited in the Doc; that edit was pulled first"


def apply_tab(db: Database, manuscript: dict, rel: str, fixes: list[dict],
              service, docs_service, config: dict | None = None,
              batch: str | None = None, label: str = "",
              collect: bool = True) -> dict:
    """Every accepted fix for one tab in one pull, edit, guarded push.
    Returns {file, applied: [fix ids], blocked: [{id, reason}], changes,
    pushed, restaged, warnings, message}. When the tab cannot be pulled,
    pushed, or its forms cannot be carried safely, nothing is applied to
    it and every fix comes back blocked with the reason."""
    from . import forms_page

    config = config or {}
    path = Path(manuscript["path"]) / rel
    links = gdocs.doc_status(db, manuscript)
    entry = links.get(rel) if isinstance(links.get(rel), dict) else {}
    linked = bool(links.get("_master_id") and entry.get("tab_id"))
    result: dict[str, Any] = {"file": rel, "applied": [], "blocked": [],
                              "changes": [], "pushed": False,
                              "restaged": 0, "warnings": [], "message": ""}
    ids = [str(f.get("id") or k) for k, f in enumerate(fixes)]

    def block_all(reason: str) -> dict:
        result["blocked"] = [{"id": i, "reason": reason}
                             for i in ids if i not in
                             {b["id"] for b in result["blocked"]}] \
            + result["blocked"]
        result["applied"] = []
        result["message"] = f"{rel}: nothing applied. {reason}"
        return result

    owner_only = structure.owner_edits_reason(_toc(manuscript), rel)
    if owner_only:
        return block_all(owner_only)
    if linked and (service is None or docs_service is None):
        return block_all(
            "this tab is in the Google Doc and the server has no Google "
            "sign-in now ('authorlm doc auth' in a terminal), so it cannot "
            "be pulled and pushed")
    if linked:
        reason, warning = _doc_first(db, manuscript, rel, service,
                                     docs_service, config)
        if reason:
            return block_all(reason)
        if warning:
            result["warnings"].append(warning)
    before_all = path.read_text(encoding="utf-8")

    taken, why, plan = _plan_again(fixes, before_all, db, manuscript, rel)
    threads = _forms(db, manuscript, rel)
    restage: list[dict] | None = None
    if threads and taken:
        kinds = {t["origin_type"] for t in threads}
        origins = ", ".join(sorted({_origin_name(t) for t in threads}))
        spans = {t["id"]: _form_span(before_all, t) for t in threads}
        inside: dict[str, list[int]] = {}
        for lo, hi, _n, k in taken:
            for t in threads:
                span = spans[t["id"]]
                if not span:
                    continue
                s, e = span
                if lo < e and s < hi or (lo == hi and s <= lo <= e):
                    if not (s <= lo and hi <= e) or \
                            fixes[k].get("kind") == "paragraph":
                        why[k] = (f"blocked by a pending form from "
                                  f"{_origin_name(t)} («{_flat(t.get('proposed_old'))[:60]}»): "
                                  "the fix crosses the form's words; rule on "
                                  "the form on Merge forms first")
                    else:
                        inside.setdefault(t["id"], []).append(k)
        reason = None
        if kinds != {api.EXTERNAL_ORIGIN}:
            reason = (f"blocked by a pending form: the tab holds forms from "
                      f"{origins}, which only their own resolve can settle; "
                      "settle them on Merge forms, then apply")
        elif any(s == (-1, -1) for s in spans.values()):
            reason = (f"blocked by a pending form from {origins}: its words "
                      "are no longer in the file as staged")
        if reason is None:
            try:
                listing = forms_page.listing(db, manuscript, service,
                                             docs_service)
            except Exception as err:  # noqa: BLE001 — Google's errors, said
                listing, reason = None, f"the forms could not be read: {err}"
            if listing is not None:
                group = next((g for g in listing["files"]
                              if g["file"] == rel), None)
                rows = {r["id"]: r for r in (group or {}).get("forms", [])}
                for t in threads:
                    r = rows.get(t["id"])
                    if r is None or not r.get("found"):
                        reason = (f"blocked by a pending form from "
                                  f"{_origin_name(t)}: it is not in the tab "
                                  "as staged")
                        break
                    if r.get("ruling"):
                        reason = (f"blocked by a pending form from "
                                  f"{_origin_name(t)}: you have ruled on it "
                                  "on Merge forms; merge it first")
                        break
                    if (r.get("current") or "") != (t.get("proposed_new")
                                                    or ""):
                        reason = (f"blocked by a pending form from "
                                  f"{_origin_name(t)}: its new words were "
                                  "edited in the Doc; merge it first")
                        break
                if reason is None:
                    restage = [{"thread": t, "seen": rows[t["id"]]["current"],
                                "fixes": inside.get(t["id"], [])}
                               for t in threads]
        if reason:
            for k in range(len(fixes)):
                why.setdefault(k, reason)
            taken = []
    # Every fix that is still in is applied; recompute on the file as it
    # stands at write time.
    kept = [k for k in range(len(fixes)) if k not in why]
    result["blocked"] = [{"id": ids[k], "reason": r, **(
        {"choice": plan["choices"][k]} if k in plan["choices"] else {})}
        for k, r in why.items()]
    if not kept:
        result["message"] = (f"{rel}: nothing applied" + (
            f". {result['blocked'][0]['reason']}" if result["blocked"] else ""))
        return result

    if restage is not None:
        for item in restage:
            got = forms_page.decide(db, manuscript, item["thread"]["id"],
                                    "decline", item["seen"])
            if "ruling" not in got:
                return block_all("the forms could not be withdrawn")
        merged = forms_page.merge(db, manuscript, rel, service, docs_service,
                                  config)
        if merged.get("stopped"):
            for item in restage:
                with contextlib.suppress(Exception):
                    forms_page.decide(db, manuscript, item["thread"]["id"],
                                      "clear", None)
            return block_all("the pending forms could not be withdrawn to "
                             "carry the fix: " + merged.get("message", ""))
    text = path.read_text(encoding="utf-8")
    sub = [fixes[k] for k in kept]
    sub_taken, sub_why, sub_plan = _plan_again(sub, text, db, manuscript,
                                               rel)
    for j, reason in sub_why.items():
        k = kept[j]
        result["blocked"].append({"id": ids[k], "reason": reason, **(
            {"choice": sub_plan["choices"][j]}
            if j in sub_plan["choices"] else {})})
    edits = [(lo, hi, n) for lo, hi, n, _j in sub_taken]
    applied_ks = sorted({kept[j] for *_x, j in sub_taken}
                        | {kept[j] for j in sub_plan["merged"]})
    new_text = apply_edits(text, edits)
    revisions: list[tuple[str, dict]] = []
    originals: list[tuple[str, dict]] = []
    if restage is not None:
        for item in restage:
            t = item["thread"]
            meta = json.loads(t.get("metadata") or "{}")
            old, new = t.get("proposed_old") or "", t.get("proposed_new") or ""
            originals.append((meta.get("origin") or "lint", {
                "old": old, "new": new, "note": t.get("note") or "",
                "anchor_paragraph": meta.get("anchor_paragraph"),
                "_index": meta.get("index", 0)}))
            if old:
                span = _form_span(text, t)
                if span and span != (-1, -1):
                    s, e = span
                    mine = [x for x in edits if s <= x[0] and x[1] <= e]
                    old = apply_edits(text[s:e], [(lo - s, hi - s, n)
                                                  for lo, hi, n in mine])
                    if mine:
                        for k in item["fixes"]:
                            fn = string_transform(fixes[k], db, manuscript,
                                                  rel, text)
                            if fn:
                                new = fn(new)
            revisions.append((meta.get("origin") or "lint", {
                "old": old, "new": new, "note": t.get("note") or "",
                "anchor_paragraph": meta.get("anchor_paragraph"),
                "_index": meta.get("index", 0)}))
    if new_text != text:
        _write(path, new_text)
    rows = changed_paragraphs(text, edits)
    pushed = True
    if linked and new_text != text:
        try:
            if not gdocs.unchanged_since_push(db, manuscript, rel):
                gdocs.push_doc(db, manuscript, rel, service=service,
                               docs_service=docs_service, guard=True)
        except Exception as err:  # noqa: BLE001 — the guard and Google's errors
            pushed = False
            _write(path, text)
            result["applied"] = []
            reason = f"the push was stopped, so the file was put back: {err}"
            result["blocked"] = [{"id": i, "reason": reason} for i in ids]
            result["message"] = f"{rel}: nothing applied. {reason}"
    if pushed:
        result["pushed"] = linked
        result["applied"] = [ids[k] for k in applied_ks]
        if new_text != text and collect:
            _collect(db, manuscript, config)
    if restage is not None:
        # The push stopped and the file was put back: the forms go back
        # as they were, not with the fix.
        staged = _restage(db, manuscript, rel,
                          revisions if pushed else originals, service,
                          docs_service, config)
        result["restaged"] = staged["written"]
        result["warnings"] += staged["warnings"]
    if pushed and rows:
        batch = batch or ko_fields("lb")["id"]
        for row in rows:
            fields = ko_fields("lc")
            fields.update(manuscript_id=manuscript["id"], batch_id=batch,
                          file=rel, rule=label or ",".join(sorted({
                              str(fixes[k].get("rule") or fixes[k]["kind"])
                              for k in applied_ks})),
                          line=row["line"], before_text=row["before"],
                          after_text=row["after"], pushed=1 if linked else 0,
                          undone_at=None,
                          restaged=json.dumps([r for _o, r in revisions])
                          if revisions else None)
            db.insert("lint_changes", fields)
        result["changes"] = rows
        result["batch"] = batch
        result["message"] = (
            f"{rel}: {len(result['applied'])} fix(es), {len(rows)} "
            f"paragraph(s) changed" + ("; pushed to the tab" if linked else
                                       "; the file has no tab"))
    return result


def _plan_again(fixes, text, db, manuscript, rel):
    """Each fix's edits on `text`, in order. Returns (taken: [(lo, hi,
    new, fix index)], why: {fix index: reason not applied}, extra:
    {"merged": fix indexes whose edit a later edit of the same paragraph
    took over (applied), "choices": {fix index: the two texts, and the
    fix that puts the later one in}}).

    Two edits of one paragraph in one batch go in order: the second is
    matched on the text the first left. When both were made on the same
    paragraph as lint found it (their old texts fold the same), the later
    edit is kept. When neither holds, the second is not dropped: it comes
    back with both texts for the author to choose."""
    taken: list[tuple[int, int, str, int]] = []
    why: dict[int, str] = {}
    merged: set[int] = set()
    choices: dict[int, dict] = {}
    for k, fix in enumerate(fixes):
        try:
            edits = edits_for(fix, text, db, manuscript, rel)
        except (ValueError, KeyError) as err:
            why[k] = str(err)
            continue
        para = fix.get("kind") == "paragraph"
        if para:
            prior = [n for n, t in enumerate(taken)
                     if fixes[t[3]].get("kind") == "paragraph"
                     and (any(lo < t[1] and t[0] < hi for lo, hi, _n in edits)
                          or not edits)]
            done = False
            for n in prior:
                lo, hi, first_new, first = taken[n]
                old, new = str(fix.get("old") or ""), str(fix.get("new") or "")
                if edits and same_paragraph(old, str(fixes[first].get("old")
                                                     or "")):
                    # The same paragraph edited twice: the later edit.
                    taken[n] = (lo, hi, edits[0][2], k)
                    merged.add(first)
                    done = True
                    break
                inner = paragraph_edits(first_new, old, new, house=house_forms(
                    db, manuscript, rel, text))
                if inner:
                    # Made on the text the first edit left.
                    taken[n] = (lo, hi, apply_edits(first_new, inner), k)
                    merged.add(first)
                    done = True
                    break
                if edits:
                    why[k] = ("another fix in this batch already edits this "
                              "paragraph; choose which text to keep")
                    choices[k] = {"kept": first_new, "other": new.strip(),
                                  "fix": {"kind": "paragraph",
                                          "file": fix.get("file"),
                                          "rule": fix.get("rule"),
                                          "line": fix.get("line"),
                                          "old": first_new,
                                          "new": new.strip()}}
                    done = True
                    break
            if done:
                continue
        if not edits:
            why[k] = ("nothing to change: the words are no longer in the "
                      "file as lint found them; run lint again")
            continue
        if any(lo < h and l < hi for lo, hi, _n in edits
               for l, h, _m, _k in taken):
            why[k] = "overlaps another fix in this batch"
            continue
        taken += [(lo, hi, n, k) for lo, hi, n in edits]
    return taken, why, {"merged": merged, "choices": choices}


def _restage(db, manuscript, rel, revisions, service, docs_service,
             config) -> dict:
    """The withdrawn forms back in the tab, each origin's in its order."""
    by_origin: dict[str, list[dict]] = {}
    for origin, rev in sorted(revisions, key=lambda r: r[1]["_index"]):
        by_origin.setdefault(origin, []).append(
            {k: v for k, v in rev.items() if k != "_index"})
    written, warnings = 0, []
    for origin, revs in by_origin.items():
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                out = api.stage_revisions(db, manuscript, rel, revs, origin,
                                          service, docs_service, config)
        except Exception as err:  # noqa: BLE001 — said, with the way back
            warnings.append(f"the {origin} forms could not be restaged "
                            f"({err}); their texts are kept in the lint log "
                            "(lint_changes.restaged)")
            continue
        written += len(out["written"])
        for rev, reason in out["failed"]:
            warnings.append(f"a {origin} form was not restaged ({reason}): "
                            f"«{_flat(rev.get('old') or rev.get('new'))[:60]}»")
    return {"written": written, "warnings": warnings}


def _group(manuscript: dict, fixes: list[dict]) -> dict[str, list[dict]]:
    by_file: dict[str, list[dict]] = {}
    for k, fix in enumerate(fixes or []):
        if fix.get("kind") not in FIX_KINDS:
            raise ValueError(f"a fix is one of {', '.join(FIX_KINDS)}")
        rel = changes.docs._resolve_relpath(manuscript, str(fix["file"]))
        by_file.setdefault(rel, []).append({**fix, "id": str(
            fix.get("id") or k)})
    if not by_file:
        raise ValueError("no fix to apply")
    return by_file


def apply(db: Database, manuscript: dict, fixes: list[dict], service,
          docs_service, config: dict | None = None,
          label: str = "") -> dict:
    """Every fix, grouped by tab, one road per tab (`apply_tab`), all of
    it before returning: the CLI's and the tests' synchronous road. The
    page uses `accept`, which returns once the file is written."""
    by_file = _group(manuscript, fixes)
    batch = ko_fields("lb")["id"]
    # One snapshot for the whole click, after every tab (a collect reads
    # the whole book, so one per tab would multiply the wait).
    tabs = [apply_tab(db, manuscript, rel, group, service, docs_service,
                      config, batch=batch, label=label, collect=False)
            for rel, group in by_file.items()]
    if any(t["changes"] for t in tabs):
        _collect(db, manuscript, config or {})
    return {"batch": batch, "tabs": tabs,
            "applied": sum(len(t["applied"]) for t in tabs),
            "blocked": sum(len(t["blocked"]) for t in tabs)}


# ------------------------------------------- the Doc, in the background
#
# Decisions (the owner's report of 2026-11-25: "when I apply a change in
# lint, it takes quite a lot of time although it should be a local file
# change. Also, other changes cannot be applied on other paragraphs or
# other tabs until one change is accepted."):
# - An Apply on the page writes the file and logs the change at once
#   (`accept`), and the tab's Doc side follows in the background: one
#   worker per manuscript takes the tabs to the Doc one at a time, and a
#   tab's fixes accepted within `SYNC_WINDOW` go in one read, edit and
#   push. One worker, not one per tab: every push reads, changes and
#   saves the manuscript's one Doc mapping, so two at once could lose a
#   tab's pushed stamp. Enforced by:
#   tests/test_lint_page.py::apply_returns_before_the_doc.
# - Each tab has one lock, held by a click's file write and by the whole
#   of its sync, so two fixes on a tab never interleave. A click never
#   waits on it: a fix accepted while its tab is syncing is kept and
#   written the moment that sync ends, then synced in the next round.
#   Enforced by: tests/test_lint_page.py::same_tab_fixes_are_serialized.
# - The Doc is never written over. When the tab has nothing newer than
#   the last push, the file is pushed (guarded). When the tab has newer
#   words, or forms are out, or the guard stops the push, the file is
#   put back as it was before these fixes and the whole old road runs
#   (`apply_tab`: three-way read, pull, edit, restage forms, guarded
#   push) with every guard it had. A tab with forms out is not written
#   at the click at all: its fixes go straight to that road.
# - A sync that cannot finish is never silent. "held": the Doc could not
#   be reached (no sign-in, Google's error, or the server restarted); the
#   change stays in the file, the tab says "not in the Doc: <reason>",
#   and Push again or Undo settle it. "withdrawn": a guard stopped it
#   (the tab and the file both changed, the tab holds an older text,
#   the tab lost most of the words, a pending form that cannot carry
#   it, the file changed after the fix); the file is as it was before
#   the fix, the log row says so, and Try again re-applies it. A change
#   is never kept in the file over newer words in the Doc: that would
#   make a conflict the owner did not ask for. Enforced by:
#   tests/test_lint_page.py::a_stopped_sync_is_shown_and_kept.

SYNC_WINDOW = 2.0   # seconds a tab's fixes wait for more before its sync


def _row_meta(doc: str, reason: str = "") -> str:
    return json.dumps({"doc": doc, **({"reason": reason} if reason else {})})


class _Tab:
    """One tab's road to the Doc."""

    def __init__(self) -> None:
        # The file, for this page: a click's write and a whole sync.
        self.lock = threading.Lock()
        self.jobs: list[dict] = []      # in the file, not yet in the Doc
        self.deferred: list[dict] = []  # accepted while the tab synced
        self.kept: list[dict] = []      # a held or withdrawn sync's jobs
        self.base: str | None = None    # the file before `jobs`
        self.expected: str | None = None  # the file as this page left it
        self.state = ""   # queued | syncing | in-doc | held | withdrawn
        self.reason = ""
        self.at = ""
        self.due = 0.0
        self.fixes: dict[str, dict] = {}  # fix id -> {state, reason}


class _Road:
    """One manuscript's tabs and the one worker that takes them to the
    Doc (see the decisions above)."""

    def __init__(self, open_db, services) -> None:
        self.open_db = open_db
        self.services = services
        self.manuscript: dict = {}
        self.guard = threading.Condition()
        self.tabs: dict[str, _Tab] = {}
        self.worker: threading.Thread | None = None
        self.busy = ""
        self.collect = False

    def tab(self, rel: str) -> _Tab:
        with self.guard:
            return self.tabs.setdefault(rel, _Tab())

    def _say(self, tab: _Tab, state: str, reason: str = "",
             ids=None, fix_state: str | None = None,
             fix_reason: str | None = None) -> None:
        with self.guard:
            tab.state, tab.reason, tab.at = state, reason, now_iso()
            for i in ids or []:
                tab.fixes[i] = {"state": fix_state or state,
                                "reason": reason if fix_reason is None
                                else fix_reason}

    # ------------------------------------------------------ the click

    def accept_tab(self, db: Database, manuscript: dict, rel: str,
                   fixes: list[dict], batch: str, label: str,
                   linked: bool, hold: bool = False) -> dict:
        ids = [str(f["id"]) for f in fixes]
        tab = self.tab(rel)
        job = {"batch": batch, "label": label, "fixes": fixes,
               "rows": [], "mode": "write", "hold": hold}
        if not tab.lock.acquire(blocking=False):
            with self.guard:
                tab.deferred.append(job)
            self._say(tab, tab.state or "queued", tab.reason, ids,
                      "deferred", "")
            return {"accepted": ids, "doc": "deferred", "message": (
                f"{rel}: accepted; written as soon as the tab's sync now "
                "running ends")}
        try:
            if linked and _forms(db, manuscript, rel):
                path = Path(manuscript["path"]) / rel
                with self.guard:
                    if not tab.jobs:
                        tab.base = tab.expected = path.read_text(
                            encoding="utf-8")
                    job["mode"] = "forms"
                    tab.jobs.append(job)
                    tab.due = time.monotonic() + SYNC_WINDOW
                self._say(tab, "queued", "", ids)
                self._kick()
                return {"accepted": ids, "doc": "queued", "message": (
                    f"{rel}: the tab has a pending form, so the fix goes "
                    "into the file, the form and the Doc together, in the "
                    "background")}
            out = self._write_job(db, manuscript, rel, tab, job, linked)
        finally:
            tab.lock.release()
        self._kick()
        return out

    def _write_job(self, db: Database, manuscript: dict, rel: str,
                   tab: _Tab, job: dict, linked: bool) -> dict:
        """The job's fixes into the file, now (the tab's lock held)."""
        fixes = job["fixes"]
        ids = [str(f["id"]) for f in fixes]
        hold = bool(job.get("hold"))
        path = Path(manuscript["path"]) / rel
        text = path.read_text(encoding="utf-8")
        taken, why, plan = _plan_again(fixes, text, db, manuscript, rel)
        blocked = [{"id": ids[k], "reason": r, **(
            {"choice": plan["choices"][k]} if k in plan["choices"] else {})}
            for k, r in why.items()]
        for b in blocked:
            with self.guard:
                tab.fixes[b["id"]] = {"state": "withdrawn",
                                      "reason": b["reason"]}
        edits = [(lo, hi, n) for lo, hi, n, _k in taken]
        applied = [ids[k] for k in sorted({k for *_x, k in taken}
                                          | plan["merged"])]
        out: dict[str, Any] = {"applied": applied, "blocked": blocked,
                               "changes": [], "doc": "", "message": ""}
        if not applied:
            out["message"] = f"{rel}: nothing applied" + (
                f". {blocked[0]['reason']}" if blocked else "")
            return out
        new_text = apply_edits(text, edits)
        rows = changed_paragraphs(text, edits)
        with self.guard:
            if not tab.jobs:
                tab.base = text
        _write(path, new_text)
        tab.expected = new_text
        rule = job["label"] or ",".join(sorted({
            str(f.get("rule") or f["kind"]) for f in fixes
            if str(f["id"]) in applied}))
        for row in rows:
            fields = ko_fields("lc")
            fields.update(manuscript_id=manuscript["id"],
                          batch_id=job["batch"], file=rel, rule=rule,
                          line=row["line"], before_text=row["before"],
                          after_text=row["after"], pushed=0,
                          undone_at=None,
                          metadata=_row_meta(
                              ("pending" if hold else "queued") if linked
                              else "none"),
                          restaged=None)
            db.insert("lint_changes", fields)
            job["rows"].append(fields["id"])
        for f in fixes:
            if f.get("rule") == "undo" and str(f["id"]) in applied:
                db.update("lint_changes", str(f["id"]),
                          {"undone_at": now_iso()})
        job["applied"] = applied
        out["changes"] = rows
        if linked and hold:
            # One by one: in the file now, in the Doc when the tab's last
            # one-by-one finding is ruled (`push`). A tab already on its
            # way keeps going and takes this with it.
            with self.guard:
                tab.jobs.append(job)
                going = tab.state == "queued"
            self._say(tab, "queued" if going else "pending", "", applied)
            out["doc"] = "queued" if going else "pending"
            out["message"] = (f"{rel}: {len(applied)} fix(es), {len(rows)} "
                              "paragraph(s) changed in the file; the tab "
                              "follows when its last finding is ruled")
        elif linked:
            with self.guard:
                tab.jobs.append(job)
                tab.due = time.monotonic() + SYNC_WINDOW
            self._say(tab, "queued", "", applied)
            out["doc"] = "queued"
            out["message"] = (f"{rel}: {len(applied)} fix(es), {len(rows)} "
                              "paragraph(s) changed in the file; the tab "
                              "follows in the background")
        else:
            self._say(tab, "in-file", "", applied)
            with self.guard:
                self.collect = True
            out["doc"] = "none"
            out["message"] = (f"{rel}: {len(applied)} fix(es), {len(rows)} "
                              "paragraph(s) changed; the file has no tab")
        return out

    # ----------------------------------------------------- the worker

    def _kick(self) -> None:
        with self.guard:
            self.guard.notify_all()
            if self.worker is None:
                self.worker = threading.Thread(target=self._run,
                                               name="lint-doc-road",
                                               daemon=True)
                self.worker.start()

    def _next(self) -> tuple[str | None, float]:
        """The queued tab due now, or how long until the next one is
        (-1: none waits)."""
        now, wait = time.monotonic(), -1.0
        for rel, tab in self.tabs.items():
            if tab.state != "queued":
                continue
            if tab.due <= now:
                return rel, 0.0
            wait = tab.due - now if wait < 0 else min(wait, tab.due - now)
        return None, wait

    def _run(self) -> None:
        db = None
        while True:
            with self.guard:
                rel, wait = self._next()
                if rel is None and wait >= 0:
                    self.guard.wait(timeout=wait)
                    continue
                if rel is None and not self.collect:
                    self.worker = None
                    self.guard.notify_all()
                    return
                self.busy = rel or "collect"
            try:
                db = db or self.open_db()
                if rel is None:
                    with self.guard:
                        self.collect = False
                    self._collect(db)
                else:
                    self._sync(db, rel)
            except Exception as err:  # noqa: BLE001 — the server stays up
                if rel is None:
                    print(f"  lint: the snapshot after a fix failed ({err})")
            finally:
                with self.guard:
                    self.busy = ""
                    self.guard.notify_all()

    def _collect(self, db: Database) -> None:
        try:
            config = self.services()[0]
        except Exception:  # noqa: BLE001 — no config: the defaults
            config = {}
        _collect(db, self.manuscript, config)

    def _sync(self, db: Database, rel: str) -> None:
        tab = self.tabs[rel]
        with tab.lock:
            with self.guard:
                jobs, tab.jobs = tab.jobs, []
                tab.state = "syncing"
                for j in jobs:
                    for i in j.get("applied") or [str(f["id"])
                                                  for f in j["fixes"]]:
                        tab.fixes[i] = {"state": "syncing", "reason": ""}
            try:
                self._take(db, rel, tab, jobs)
            except Exception as err:  # noqa: BLE001 — said on the tab
                tab.kept = jobs + tab.kept
                reason = f"the sync stopped: {type(err).__name__}: {err}"
                self._mark(db, rel, "held", reason)
                self._say(tab, "held", reason, [
                    i for j in jobs for i in (j.get("applied") or [
                        str(f["id"]) for f in j["fixes"]])])
            finally:
                # Fixes accepted while this ran: into the file now, and
                # to the Doc in the next round.
                with self.guard:
                    deferred, tab.deferred = tab.deferred, []
                for job in deferred:
                    self._write_job(db, self.manuscript, rel, tab, job, True)

    def _take(self, db: Database, rel: str, tab: _Tab,
              jobs: list[dict]) -> None:
        manuscript = self.manuscript
        ids = [i for j in jobs for i in (j.get("applied") or [
            str(f["id"]) for f in j["fixes"]])]
        path = Path(manuscript["path"]) / rel

        def held(reason: str) -> None:
            # The change stays in the file; the Doc does not have it.
            tab.kept = jobs + tab.kept
            self._mark(db, rel, "held", reason)
            self._say(tab, "held", reason, ids)

        owner_only = _owner_only(manuscript, rel)
        if owner_only:
            # Marked the owner's alone after the click: this page's own
            # change comes out again, and nothing goes to the Doc.
            if (jobs and tab.base is not None
                    and path.read_text(encoding="utf-8") == tab.expected):
                _write(path, tab.base)
                tab.expected, tab.base = tab.base, None
                return self._withdraw_kept(db, rel, tab, jobs, ids,
                                           owner_only)
            return held(owner_only)
        try:
            config, service, docs_service = self.services()
        except Exception as err:  # noqa: BLE001 — said on the tab
            config, service, docs_service = {}, None, None
            signin = str(err)
        else:
            signin = ""
        if service is None or docs_service is None:
            return held("the server has no Google sign-in now ('authorlm "
                        "doc auth' in a terminal)" + (
                            f": {signin}" if signin else ""))
        try:
            view = gdocs.doc_three_way(db, manuscript, rel, service,
                                       docs_service)
        except Exception as err:  # noqa: BLE001 — Google's errors, said
            return held(f"the tab could not be read: {err}")
        carry = any(j["mode"] == "forms" for j in jobs)
        forms = _forms(db, manuscript, rel)
        stopped = ""
        if not carry and view["state"] == "unchanged":
            return self._done(db, rel, tab, ids)
        if not carry and not forms and view["state"] == "local_ahead":
            try:
                gdocs.push_doc(db, manuscript, rel, service=service,
                               docs_service=docs_service, guard=True)
            except Exception as err:  # noqa: BLE001 — the guard, said
                stopped = str(err)
            else:
                return self._done(db, rel, tab, ids)
        # The tab has newer words, or forms are out, or the push was
        # stopped: the file goes back to before these fixes and the whole
        # tab road runs, with every guard it has.
        if not jobs:
            return held(
                "the file and its tab both changed since the last push"
                + (f" ({stopped})" if stopped else "")
                + "; settle it under Conflicts on Merge forms, or Undo")
        now = path.read_text(encoding="utf-8")
        if now != tab.expected:
            return self._withdraw_kept(
                db, rel, tab, jobs, ids,
                "the file was changed by something else after the fix, so "
                "it was not taken to the Doc; the change is still in the "
                "file. Undo it, or push the file with 'authorlm doc push "
                f"{rel}'", put_back=False)
        if tab.base is None:
            return held("the file's text before the fix is not known; "
                        "Undo it, or settle it under Conflicts on Merge forms")
        # Put the file back to before these fixes, then the whole tab road
        # (pull when the Doc is ahead, re-apply, guarded push). If that
        # applies nothing, restore the pre-fix text: apply_tab may have
        # pulled the Doc first, and leaving the pull would drop the local
        # fixes while saying withdrawn / "as it was" (seen 2026-12-01).
        saved_base = tab.base
        _write(path, saved_base)
        fixes = [f for j in jobs for f in j["fixes"]]
        result = apply_tab(db, manuscript, rel, fixes, service,
                           docs_service, config, batch=jobs[0]["batch"],
                           label=jobs[0]["label"] if len(jobs) == 1 else "",
                           collect=False)
        done = set(result["applied"])
        if not done:
            _write(path, saved_base)
            tab.expected = saved_base
            tab.base = None
            reason = (result["blocked"][0]["reason"] if result["blocked"]
                      else "nothing to change")
            return self._withdraw_kept(db, rel, tab, jobs, ids, reason)
        tab.expected = path.read_text(encoding="utf-8")
        tab.base = None
        # The old road logged the paragraphs as they are now (pulled and
        # fixed); the click's rows, made before the pull, give way to them.
        for j in jobs:
            for row_id in j["rows"]:
                db.update("lint_changes", row_id,
                          {"metadata": _row_meta("replaced")})
        reasons = {b["id"]: b["reason"] for b in result["blocked"]}
        self._undo_back(db, [f for f in fixes if str(f["id"]) in reasons])
        for f in fixes:
            if f.get("rule") == "undo" and str(f["id"]) in done:
                db.update("lint_changes", str(f["id"]),
                          {"undone_at": now_iso()})
        with self.guard:
            for i in ids:
                tab.fixes[i] = ({"state": "withdrawn", "reason": reasons[i]}
                                if i in reasons else
                                {"state": "in-doc", "reason": ""})
            tab.state, tab.at = "in-doc", now_iso()
            tab.reason = "; ".join(result["warnings"])
            self.collect = True

    def _done(self, db: Database, rel: str, tab: _Tab, ids) -> None:
        tab.kept = []
        tab.base = None
        self._mark(db, rel, "in-doc")
        self._say(tab, "in-doc", "", ids)
        with self.guard:
            self.collect = True

    def _withdraw_kept(self, db, rel, tab, jobs, ids, reason,
                       put_back: bool = True) -> None:
        """A guard stopped the sync. put_back: the file is as it was
        before the fixes (their rows say "withdrawn", an undo is not
        undone). Else the change is in the file and held for the owner."""
        tab.kept = jobs + tab.kept
        if not put_back:
            self._mark(db, rel, "held", reason)
            self._say(tab, "held", reason, ids)
            return
        for j in jobs:
            for row_id in j["rows"]:
                db.update("lint_changes", row_id,
                          {"metadata": _row_meta("withdrawn", reason)})
        self._undo_back(db, [f for j in jobs for f in j["fixes"]])
        self._say(tab, "withdrawn", reason, ids)
        with self.guard:
            self.collect = True

    def _undo_back(self, db: Database, fixes: list[dict]) -> None:
        """An undo that did not reach the file: its rows are not undone."""
        for f in fixes:
            if f.get("rule") == "undo":
                db.update("lint_changes", str(f["id"]), {"undone_at": None})

    def _mark(self, db: Database, rel: str, doc: str,
              reason: str = "") -> None:
        """The tab's rows still waiting for the Doc: in it now (pushed),
        or held with the reason."""
        rows = db.all(
            "SELECT id, metadata FROM lint_changes WHERE manuscript_id = ? "
            "AND file = ? AND pushed = 0", (self.manuscript["id"], rel))
        for r in rows:
            meta = json.loads(r["metadata"] or "{}")
            if meta.get("doc") not in ("queued", "held", "pending"):
                continue
            db.update("lint_changes", r["id"], {
                "pushed": 1 if doc == "in-doc" else 0,
                "metadata": _row_meta(doc, reason)})

    # ----------------------------------------------- retry and status

    def retry(self, db: Database, rel: str) -> dict:
        """Held: send the tab again (Push again). Withdrawn: apply its
        fixes again, as a new Apply would (Try again)."""
        tab = self.tab(rel)
        if not tab.lock.acquire(blocking=False):
            return {"file": rel, "state": tab.state,
                    "message": f"{rel} is syncing now; it is sent after"}
        try:
            with self.guard:
                kept, tab.kept = tab.kept, []
                withdrawn = tab.state == "withdrawn"
                if not withdrawn:
                    tab.jobs = kept + tab.jobs
                    tab.state, tab.due = "queued", time.monotonic()
                    for job in kept:
                        for i in job.get("applied") or [
                                str(f["id"]) for f in job["fixes"]]:
                            tab.fixes[i] = {"state": "queued", "reason": ""}
        finally:
            tab.lock.release()
        for job in kept if withdrawn else []:
            self.accept_tab(db, self.manuscript, rel, job["fixes"],
                            job["batch"], job["label"], True)
        self._kick()
        return {"file": rel, "state": tab.state}

    def push(self, db: Database, rel: str) -> dict:
        """Push to the Doc now: the tab's one-by-one fixes, held in the
        file until its last finding is ruled, go in one read, edit and
        guarded push (the same road as every other fix)."""
        tab = self.tab(rel)
        with self.guard:
            if tab.state in ("queued", "syncing"):
                return {"file": rel, "state": tab.state}
            if tab.state != "pending" and not _pending(db, self.manuscript,
                                                       rel):
                return {"file": rel, "state": tab.state,
                        "message": f"{rel}: nothing waits for the Doc"}
            tab.state, tab.due, tab.at = "queued", time.monotonic(), now_iso()
            for job in tab.jobs:
                for i in job.get("applied") or []:
                    tab.fixes[i] = {"state": "queued", "reason": ""}
        self._kick()
        return {"file": rel, "state": "queued"}

    def status(self, db: Database) -> dict:
        with self.guard:
            tabs = {rel: {"state": t.state, "reason": t.reason, "at": t.at,
                          "waiting": sum(len(j["fixes"]) for j in
                                         t.jobs + t.deferred),
                          "fixes": dict(t.fixes)}
                    for rel, t in self.tabs.items() if t.state}
            busy = bool(self.busy or any(
                t.state in ("queued", "syncing") for t in self.tabs.values()))
        # Rows a sync never finished (the server restarted): held.
        for r in db.all(
                "SELECT file, metadata FROM lint_changes WHERE manuscript_id "
                "= ? AND pushed = 0 AND undone_at IS NULL",
                (self.manuscript["id"],)):
            meta = json.loads(r["metadata"] or "{}")
            if meta.get("doc") == "pending" and r["file"] not in tabs:
                tabs[r["file"]] = {"state": "pending", "reason": "", "at": "",
                                   "waiting": 0, "fixes": {}}
            elif meta.get("doc") in ("queued", "held") and r["file"] not in tabs:
                tabs[r["file"]] = {
                    "state": "held", "at": "", "waiting": 0, "fixes": {},
                    "reason": meta.get("reason") or (
                        "the server restarted before this change reached "
                        "the Doc; it is in the file. Push again sends it")}
        # How many one-by-one fixes the file is ahead of its tab.
        for rel, t in tabs.items():
            t["ahead"] = len(_pending(db, self.manuscript, rel))
        return {"tabs": tabs, "busy": busy}

    def flush(self) -> None:
        """Every queued tab due now (the tests: the window, without
        waiting it out)."""
        with self.guard:
            for tab in self.tabs.values():
                tab.due = 0.0
        self._kick()

    def idle(self) -> bool:
        with self.guard:
            return self.worker is None and not self.busy


def _pending(db: Database, manuscript: dict, rel: str) -> list[str]:
    """The one-by-one applies (batches) in the file and not yet in its
    tab; undos, and applies undone, left out."""
    rows = db.all(
        "SELECT batch_id, rule, metadata FROM lint_changes WHERE "
        "manuscript_id = ? AND file = ? AND pushed = 0 AND undone_at IS NULL",
        (manuscript["id"], rel))
    return sorted({r["batch_id"] for r in rows if r["rule"] != "undo"
                   and json.loads(r["metadata"] or "{}").get("doc")
                   == "pending"})


_ROADS: dict[tuple, _Road] = {}
_ROADS_LOCK = threading.Lock()


def road(session) -> _Road:
    """The manuscript's road to the Doc, made once per server."""
    key = (str(session.workspace), session.manuscript["id"])
    with _ROADS_LOCK:
        r = _ROADS.get(key)
        if r is None:
            r = _ROADS[key] = _Road(session._thread_db,
                                    session._doc_services)
        # Tests swap the session's services; the road reads them per sync.
        r.services = session._doc_services
        r.manuscript = dict(session.manuscript)
        return r


def settle(timeout: float = 60.0) -> bool:
    """Wait until every road is idle (the tests, and a clean stop)."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        with _ROADS_LOCK:
            roads = list(_ROADS.values())
        if all(r.idle() for r in roads):
            return True
        time.sleep(0.02)
    return False


def accept(db: Database, manuscript: dict, fixes: list[dict], doc_road: _Road,
           services, label: str = "", hold: bool = False) -> dict:
    """The page's Apply: every fix into its file now, logged, and each
    tab queued for the Doc (see the decisions above). Returns {batch,
    tabs: [{file, applied, accepted, blocked, changes, doc, message}],
    applied, blocked}. Blocked at once, nothing written: a file only the
    owner edits, and a tab in the Doc while the server has no sign-in.

    `hold` (a one-by-one ruling): the file is written now and the tab is
    left for `push`, which the page sends when the tab's last one-by-one
    finding is ruled. Before the first such write the tab is read three
    ways (`_doc_first`): edits only the Doc has are pulled first, and a
    tab changed on both sides stops it with nothing written."""
    by_file = _group(manuscript, fixes)
    batch = ko_fields("lb")["id"]
    links = gdocs.doc_status(db, manuscript)
    signed_in: bool | None = None
    tabs = []
    for rel, group in by_file.items():
        ids = [str(f["id"]) for f in group]
        out = {"file": rel, "applied": [], "accepted": [], "blocked": [],
               "changes": [], "doc": "", "message": "", "batch": batch,
               "pushed": False, "restaged": 0, "warnings": []}
        entry = links.get(rel) if isinstance(links.get(rel), dict) else {}
        linked = bool(links.get("_master_id") and entry.get("tab_id"))
        reason = _owner_only(manuscript, rel)
        if reason is None and linked:
            if signed_in is None:
                try:
                    _c, service, docs_service = services()
                    signed_in = service is not None and docs_service is not None
                except Exception:  # noqa: BLE001 — no sign-in
                    signed_in = False
            if not signed_in:
                reason = ("this tab is in the Google Doc and the server has "
                          "no Google sign-in now ('authorlm doc auth' in a "
                          "terminal), so it cannot be pulled and pushed")
        if (reason is None and linked and hold
                and doc_road.tab(rel).state not in ("pending", "queued",
                                                    "syncing")
                and not _pending(db, manuscript, rel)
                and not _forms(db, manuscript, rel)):
            # The first one-by-one write since the tab was last in step:
            # the Doc's own edits come down first, or nothing is written.
            config, service, docs_service = services()
            reason, warning = _doc_first(db, manuscript, rel, service,
                                         docs_service, config)
            if warning:
                out["warnings"].append(warning)
        if reason:
            out["blocked"] = [{"id": i, "reason": reason} for i in ids]
            out["message"] = f"{rel}: nothing applied. {reason}"
            tabs.append(out)
            continue
        out.update(doc_road.accept_tab(db, manuscript, rel, group, batch,
                                       label, linked, hold))
        tabs.append(out)
    return {"batch": batch, "tabs": tabs,
            "applied": sum(len(t["applied"]) for t in tabs),
            "accepted": sum(len(t["accepted"]) for t in tabs),
            "blocked": sum(len(t["blocked"]) for t in tabs)}


def _owner_only(manuscript: dict, rel: str) -> str | None:
    """Why no automated pass may write `rel` (toc.toml's `edits =
    "owner"`, structure.owner_edits_reason: the one check every automated
    write road makes), or None. Asked at the click and again before the
    background sync."""
    return structure.owner_edits_reason(_toc(manuscript), rel)


# ------------------------------------------------------------ the log

def log(db: Database, manuscript: dict, limit: int = 200) -> list[dict]:
    """The changes this page made, newest batch first, each paragraph's
    text before and after, and where it stands with the Doc (`doc`:
    in-doc, queued, held, withdrawn, none; `reason`)."""
    rows = [dict(r) for r in db.all(
        "SELECT id, batch_id, file, rule, line, before_text, after_text, "
        "pushed, undone_at, created_at, metadata FROM lint_changes WHERE "
        "manuscript_id = ? ORDER BY created_at DESC, id LIMIT ?",
        (manuscript["id"], limit))]
    batches: dict[str, dict] = {}
    for r in rows:
        meta = json.loads(r.pop("metadata") or "{}")
        if meta.get("doc") == "replaced":
            continue     # a click's row the tab's whole road re-logged
        r["doc"] = "in-doc" if r["pushed"] else meta.get("doc") or "none"
        r["reason"] = meta.get("reason") or ""
        r["segments"] = word_diff(r["before_text"], r["after_text"])
        b = batches.setdefault(r["batch_id"], {
            "batch": r["batch_id"], "at": r["created_at"], "changes": []})
        b["changes"].append(r)
    return list(batches.values())


def _undo_fixes(db: Database, manuscript: dict, ids: list[str]) -> list[dict]:
    if not ids:
        raise ValueError("name the changes to undo")
    marks = ",".join("?" for _ in ids)
    rows = [dict(r) for r in db.all(
        f"SELECT * FROM lint_changes WHERE manuscript_id = ? AND "
        f"undone_at IS NULL AND (id IN ({marks}) OR batch_id IN ({marks}))",
        (manuscript["id"], *ids, *ids))]
    rows = [r for r in rows if json.loads(r.get("metadata") or "{}")
            .get("doc") not in ("withdrawn", "replaced")]
    if not rows:
        raise LookupError("nothing to undo: no such change, or already undone")
    return [{"id": r["id"], "kind": "paragraph", "file": r["file"],
             "old": r["after_text"], "new": r["before_text"],
             "line": r["line"], "rule": "undo"} for r in rows]


def undo(db: Database, manuscript: dict, ids: list[str], service,
         docs_service, config: dict | None = None) -> dict:
    """Put the logged paragraphs back as they were, through the same road;
    the undone rows are marked, and the undo is itself logged (the
    synchronous road, as `apply`)."""
    fixes = _undo_fixes(db, manuscript, ids)
    out = apply(db, manuscript, fixes, service, docs_service, config,
                label="undo")
    done = {i for t in out["tabs"] for i in t["applied"]}
    for f in fixes:
        if f["id"] in done:
            db.update("lint_changes", f["id"], {"undone_at": now_iso()})
    return out


# ----------------------------------------------------------- dispatch

def dispatch(method: str, params: dict[str, Any], session) -> dict:
    """`lint.run`, `lint.preview`, `lint.apply`, `lint.accept`,
    `lint.ignore`, `lint.log`, `lint.undo`, `lint.status`, `lint.retry`,
    `lint.push`.
    Apply and undo write the file and return; the tab's pull and push run
    on the manuscript's road in the background (`status` says where each
    tab stands, `retry` sends a held tab again)."""
    manuscript = session.manuscript
    db = session._thread_db()

    if method == "run":
        return run(db, manuscript, [str(f) for f in params.get("files") or []],
                   [str(r) for r in params.get("rules") or []] or None)
    if method == "preview":
        return preview(db, manuscript, list(params.get("fixes") or []))
    if method == "apply":
        return accept(db, manuscript, list(params.get("fixes") or []),
                      road(session), session._doc_services,
                      hold=bool(params.get("hold")))
    if method == "accept":
        return changes.lint_accept(db, manuscript,
                                   [str(w) for w in params.get("words") or []])
    if method == "ignore":
        return ignore(Path(manuscript["path"]), str(params.get("id") or ""),
                      str(params.get("rule") or ""),
                      str(params.get("file") or ""),
                      str(params.get("quote") or ""))
    if method == "log":
        return {"batches": log(db, manuscript)}
    if method == "undo":
        ids = [str(i) for i in params.get("ids") or []]
        fixes = _undo_fixes(db, manuscript, ids)
        # Undoing a fix that waits for the Doc waits with it.
        marks = ",".join("?" for _ in ids)
        hold = any(json.loads(r["metadata"] or "{}").get("doc") == "pending"
                   for r in db.all(
                       f"SELECT metadata FROM lint_changes WHERE "
                       f"manuscript_id = ? AND (id IN ({marks}) OR batch_id "
                       f"IN ({marks}))", (manuscript["id"], *ids, *ids)))
        return accept(db, manuscript, fixes, road(session),
                      session._doc_services, label="undo", hold=hold)
    if method == "status":
        return road(session).status(db)
    if method == "push":
        rel = changes.docs._resolve_relpath(manuscript,
                                            str(params.get("file") or ""))
        return road(session).push(db, rel)
    if method == "retry":
        rel = changes.docs._resolve_relpath(manuscript,
                                            str(params.get("file") or ""))
        return road(session).retry(db, rel)
    return {"error": f"unknown method 'lint.{method}'"}
