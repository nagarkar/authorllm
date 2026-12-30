"""The Merge forms page: every open outside revision of a manuscript in one
place, ruled on there and merged one file at a time.

An outside caller (`revise stage`) puts its revisions in a file's Doc tab as
`<<old>>{{new}}` forms; the author rules on them in the tab and `revise
resolve` lands them. A filter pass on the Doc road (`filter push`) and a
lens (`lens push`) put their forms there the same way, and `filter
resolve` / `lens resolve` land them. With forms spread over many tabs
the author hunted for them; this page lists them all, grouped by file, in
reading order (files as `toc.toml` orders them, a file's forms as they sit
in its tab), with the text each form's
green half holds NOW (so an edit the author made in the Doc shows), the
paragraph around it, and Accept / Edit / Decline.

A ruling is held on its thread (`metadata.page_ruling`) until the file is
merged; nothing touches the Doc or the file before that. Merge does, for one
file, what the author would do by hand, and stops where a person must look:

1. Read the file three ways (`gdocs.doc_three_way`). Changed on both sides
   since the last push (`conflict`): stop, show both sides of `doc diff`.
   No forced pull (it drops local edits) and no push over it. Such a
   file is settled under Conflicts instead (`land_conflict`, below),
   once its forms are merged.
2. Every form still in the tab has a ruling, and its green half still reads
   as it did when it was ruled; otherwise stop and say which.
3. Only the tab moved (`doc_ahead`): pull it first, an ordinary pull. A tab
   whose text is an OLDER version of the local file is stale, not an edit,
   and is never pulled (2026-11-10: a staging pulled a stale tab over the
   file and reverted another session's accepted edits).
4. `api.resolve_revisions` per outside caller, `api.filter_resolve` per
   filter run, `api.lens_resolve` once for all the file's lens forms,
   with the page's rulings applied to the tab's text as if typed there (`rulings`). The outside caller's resolve keeps a local
   edit the tab has not seen, puts the illustration embed lines back, and
   clears the tab; a lens's resolve clears its own forms in place; a
   filter's resolve leaves the tab to step 6, as the filter protocol's
   `doc push` after `filter resolve`.
5. Every `![](_illustrations/...)` line the file had is still there, or is
   put back under its tag; one that cannot be is said, and nothing is
   pushed.
6. A guarded push (`push_doc(guard=True)`) when the tab is not yet the file.

A comic strip's forms are on its lines' words only (`comic`, merge forms
on lines): each card names the panel and the speaker (`strip`) and its
passage is the line, an edit keeps to the balloon's words, and merge stops
(`strip`) before anything lands when the tab would change a line's speaker
or the number or order of a panel's lines. The strip editor rules on and
merges the same forms through `strip_method` (`stripForms`, `ruleForm`,
`mergeStrip` on `/api/comic`).

The page is `/api/forms` on the audiobook server (`audiobook_server.py`);
`dispatch` is its transport, as `devedit.dispatch` is the Dev edit's.
"""

from __future__ import annotations

import contextlib
import difflib
import io
import json
import re
import threading
import time
import traceback
from pathlib import Path
from typing import Any

from . import api, comic, form_grammar, gdocs, structure
from .db import Database, loads, now_iso
from .normalize import clamp, normalize_markdown
from .revisions import EMBED_LINE, strip_embed_lines

RULING_KEY = "page_ruling"
# When the author put other words over the form's paragraph (`supersede`).
SUPERSEDED_KEY = "superseded_at"
# The producers whose forms are ruled and merged here: outside callers
# (`revise stage`), filter passes on the Doc road (`filter push`) and
# lenses (`lens push`). Every file with an open form from any of them is
# listed.
PRODUCERS = (api.EXTERNAL_ORIGIN, api.FILTER_ORIGIN, api.LENS_ORIGIN)
_IN = ", ".join("?" for _ in PRODUCERS)
VERDICTS = ("accept", "edit", "decline")
# A held ruling may also be "delete": an edit that cleared the form's words
# (`_deletion`); it is never sent as a verdict.


# ----------------------------------------------------------------- reading

def open_threads(db: Database, manuscript: dict,
                 file: str | None = None) -> dict[str, list[dict]]:
    """file → its open threads (`written`) from the page's producers, in
    staging order, each with `origin`: the outside caller's name, the
    filter's, or the lens's. Files with none are absent."""
    sql = ("SELECT * FROM doc_threads WHERE manuscript_id = ? "
           f"AND origin_type IN ({_IN}) AND state = 'written'")
    args: list[Any] = [manuscript["id"], *PRODUCERS]
    if file is not None:
        sql += " AND file = ?"
        args.append(file)
    out: dict[str, list[dict]] = {}
    filters: dict[str, str] = {}
    for row in db.all(sql + " ORDER BY created_at, id", tuple(args)):
        t = dict(row)
        if t["origin_type"] == api.FILTER_ORIGIN:
            run_id = (t.get("origin_id") or "").split(":", 1)[0]
            if run_id not in filters:
                run = db.one("SELECT filter FROM filter_runs WHERE id = ?",
                             (run_id,))
                filters[run_id] = run["filter"] if run else ""
            t["origin"] = filters[run_id]
        elif t["origin_type"] == api.LENS_ORIGIN:
            # origin_id is '<lens>@<hash>:<file>:<ordinal>'.
            t["origin"] = (t.get("origin_id") or "").split(":", 1)[0] \
                .split("@", 1)[0]
        else:
            t["origin"] = _meta(t).get("origin") or ""
        out.setdefault(t["file"], []).append(t)
    return out


def _meta(thread: dict) -> dict:
    return loads(thread.get("metadata"), {}) or {}


def ruling_of(thread: dict) -> dict | None:
    """The page's held ruling on a thread: {verdict, text, seen, at}."""
    return _meta(thread).get(RULING_KEY)


def supersede(db: Database, manuscript: dict, file: str, old: str,
              origin: str) -> list[str]:
    """The author put other words over the paragraph `old`: `origin`'s open
    forms that replace that same text can never land beside them (a merge
    stops on the paragraph), so they are marked as overtaken. Local only;
    `retire_superseded` takes them out of the tab. Returns their ids. None
    is marked when the file, read before the edit, has those words in two
    paragraphs: the form may be the other one's."""
    path = Path(manuscript["path"]) / file
    same = [b for b in _BREAK.split(path.read_text(encoding="utf-8"))
            if b.strip() == old.strip()]
    if len(same) > 1:
        return []
    out = []
    for t in open_threads(db, manuscript, file).get(file, []):
        meta = _meta(t)
        if (t["origin_type"] == api.EXTERNAL_ORIGIN and t["origin"] == origin
                and (t.get("proposed_old") or "").strip() == old.strip()
                and not meta.get(SUPERSEDED_KEY)):
            meta[SUPERSEDED_KEY] = now_iso()
            db.update("doc_threads", t["id"], {"metadata": json.dumps(meta)})
            out.append(t["id"])
    return out


def unsupersede(db: Database, ids: list[str]) -> None:
    """Take the mark back: the edit that overtook these forms was not made."""
    for i in ids:
        meta = _meta(dict(db.one("SELECT * FROM doc_threads WHERE id = ?", (i,))))
        meta.pop(SUPERSEDED_KEY, None)
        db.update("doc_threads", i, {"metadata": json.dumps(meta)})


def is_superseded(thread: dict) -> bool:
    return bool(_meta(thread).get(SUPERSEDED_KEY))


def retire_superseded(db: Database, manuscript: dict, file: str,
                      services) -> int:
    """Take the file's overtaken forms out of its tab, form and record
    together, keeping the old text there (the push brings the author's
    words). `services()` gives the two Google services, and is not called
    when there is none. Returns how many went."""
    groups: dict[str, list[str]] = {}
    for t in open_threads(db, manuscript, file).get(file, []):
        if is_superseded(t):
            groups.setdefault(t["origin"], []).append(t["id"])
    if not groups:
        return 0
    service, docs_service = services()
    return sum(len(api.withdraw_revisions(db, manuscript, file, origin, service,
                                          docs_service, ids=ids))
               for origin, ids in groups.items())


def waiting(db: Database, manuscript: dict, file: str) -> dict[str, int]:
    """How the file's open forms stand, from the records alone: `ruled`,
    `undecided`, and `others` (forms not ruled on this page)."""
    threads = open_threads(db, manuscript, file).get(file, [])
    ruled = sum(1 for t in threads if ruling_of(t))
    return {"ruled": ruled, "undecided": len(threads) - ruled,
            "others": sum(_other_forms(db, manuscript, file).values())}


def _other_forms(db: Database, manuscript: dict, file: str) -> dict[str, int]:
    """origin_type → how many of its forms are out in `file`'s tab, for
    every producer not ruled here (a critique, a margin proposal). They
    also block new forms."""
    rows = db.all(
        "SELECT origin_type, COUNT(*) AS n FROM doc_threads WHERE "
        "manuscript_id = ? AND file = ? AND state = 'written' "
        f"AND origin_type NOT IN ({_IN}) GROUP BY origin_type",
        (manuscript["id"], file, *PRODUCERS))
    return {r["origin_type"]: r["n"] for r in rows}


_BREAK = re.compile(r"\n[ \t]*\n")


def _paragraph_around(text: str, start: int, end: int) -> tuple[str, str]:
    """The text of the blank-line paragraph around text[start:end], before
    and after that span, every other form in it read as its old half."""
    breaks = list(_BREAK.finditer(text))
    p_start = max((m.end() for m in breaks if m.end() <= start), default=0)
    p_end = min((m.start() for m in breaks if m.start() >= end),
                default=len(text.rstrip("\n")))
    before = form_grammar.strip_pending(text[p_start:start])[0]
    after = form_grammar.strip_pending(text[end:p_end])[0]
    return before, after


def _paragraph_before(text: str, start: int) -> str:
    """The paragraph that ends before position `start` (an addition's
    anchor), its forms read as their old halves."""
    head = text[:start].rstrip()
    breaks = list(_BREAK.finditer(head))
    at = breaks[-1].end() if breaks else 0
    return form_grammar.strip_pending(head[at:])[0]


# A word diff for a card: kept words plain, removed words struck, inserted
# words green, in reading order, so a form that keeps most of its old text
# (a lens that prepends one sentence) does not read as all changed.
_TOKEN = re.compile(r"\w+(?:['\u2019]\w+)*|\s+|[^\w\s]")


def _tokens(text: str) -> list[str]:
    return _TOKEN.findall(text or "")


def _tiny(text: str) -> bool:
    """An equal run too small to stand between two changes: whitespace or
    punctuation alone, or one short word with its spaces."""
    words = re.findall(r"\w+", text)
    return not words or (len(words) == 1 and len(words[0]) <= 3
                         and len(text) <= 6)


def word_diff(old: str, new: str) -> list[dict]:
    """Segments [{op: equal|delete|insert, text}] taking `old` to `new`,
    over word, space and punctuation tokens. A tiny equal run between two
    changes is folded into them, and each change reads delete then insert."""
    a, b = _tokens(old), _tokens(new)
    chunks: list[list[str]] = []  # [kind, old text, new text]
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(
            None, a, b, autojunk=False).get_opcodes():
        chunks.append(["equal" if tag == "equal" else "change",
                       "".join(a[i1:i2]), "".join(b[j1:j2])])
    for i in range(1, len(chunks) - 1):
        if (chunks[i][0] == "equal" and chunks[i - 1][0] == "change"
                and chunks[i + 1][0] == "change" and _tiny(chunks[i][1])):
            chunks[i][0] = "change"
    merged: list[list[str]] = []
    for c in chunks:
        if merged and merged[-1][0] == c[0] == "change":
            merged[-1][1] += c[1]
            merged[-1][2] += c[2]
        else:
            merged.append(list(c))
    out: list[dict] = []
    for kind, o, n in merged:
        if kind == "equal":
            out.append({"op": "equal", "text": o})
            continue
        if o:
            out.append({"op": "delete", "text": o})
        if n:
            out.append({"op": "insert", "text": n})
    return out


def _form_row(thread: dict, form: dict | None, marked: str | None,
              local: str) -> dict:
    meta = _meta(thread)
    old = thread.get("proposed_old") or ""
    row: dict[str, Any] = {
        "id": thread["id"], "origin": thread.get("origin") or "",
        "producer": thread["origin_type"],
        "note": thread.get("note") or "", "kind": "replace" if old else "insert",
        "old": old, "proposed": thread.get("proposed_new") or "",
        "current": None, "found": form is not None,
        "prefix": "", "suffix": "", "anchor": "",
        "ruling": ruling_of(thread)}
    if form is not None and marked is not None:
        row["current"] = form["new"]
        if old:
            row["prefix"], row["suffix"] = _paragraph_around(
                marked, form["start"], form["end"])
        else:
            row["anchor"] = _paragraph_before(marked, form["start"])
    elif old and old in local:
        at = local.find(old)
        row["prefix"], row["suffix"] = _paragraph_around(
            local, at, at + len(old))
    row["edited_in_doc"] = (row["current"] is not None
                            and row["current"] != row["proposed"])
    row["strip"] = None
    where = meta.get("strip")
    if where:
        # A comic strip's line: the card shows the panel and the speaker,
        # and its passage is the line alone (prefix up to the words), not the
        # whole panel's paragraph with its picture tag.
        row["strip"] = {"panel": int(where.get("panelIndex") or 0) + 1,
                        "key": where.get("panel"), "n": int(where["n"]),
                        "speaker": where.get("speaker") or "",
                        "kind": where.get("kind") or "speech"}
        text, start, end = ((marked, form["start"], form["end"])
                            if form is not None and marked is not None
                            else (local, local.find(old), local.find(old) + len(old))
                            if old and old in local else (None, 0, 0))
        if text is not None:
            head = text.rfind("\n", 0, start) + 1
            tail = text.find("\n", end)
            row["prefix"] = text[head:start]
            row["suffix"] = text[end:tail if tail >= 0 else len(text)]
    return _apply_ruling(row, ruling_of(thread))


def summary(db: Database, manuscript: dict) -> dict:
    """The manuscript's forms at a glance, for every page's header (author's
    ask 2026-11-21: one count the whole app shares): open forms, how many of
    them already carry a ruling, and the same per tab. Read from the
    database alone, so it is cheap to poll."""
    tabs = {}
    for rel, threads in open_threads(db, manuscript).items():
        ruled = sum(1 for t in threads if ruling_of(t))
        tabs[rel] = {"open": len(threads), "ruled": ruled}
    return {"open": sum(t["open"] for t in tabs.values()),
            "ruled": sum(t["ruled"] for t in tabs.values()),
            "tabs": tabs}


def _ruled_neighbours(forms: list[dict]) -> list[dict]:
    """Each card's prefix and suffix with the other forms of its file that
    are already accepted or edited read as what they will land as, not as
    their old words (author's ask 2026-11-21: after accepting one form in a
    paragraph, an edit of the other must build on it). The old-half text
    stays in prefix_old / suffix_old so this can run again on every read."""
    landing = {}
    for f in forms:
        r = f.get("ruling") or {}
        if f.get("old") and r.get("verdict") in ("accept", "edit") \
                and not r.get("context"):
            landing[f["id"]] = (f["old"], r["text"] if r["verdict"] == "edit"
                                else r["seen"])
    for f in forms:
        f.setdefault("prefix_old", f.get("prefix", ""))
        f.setdefault("suffix_old", f.get("suffix", ""))
        pre, suf = f["prefix_old"], f["suffix_old"]
        for fid, (old, new) in landing.items():
            if fid == f["id"]:
                continue
            pre, suf = pre.replace(old, new, 1) if old in pre else pre, \
                suf.replace(old, new, 1) if old in suf else suf
        f["prefix"], f["suffix"] = pre, suf
    return forms


def _apply_ruling(row: dict, ruling: dict | None) -> dict:
    """Set `row`'s ruling (and its staleness and diff) from `ruling`, the
    one held on its thread now. The cached listing (below) runs this again
    on every read, so a ruling made since the Doc was read shows at once."""
    row["ruling"] = ruling
    # A ruling made on a green half the tab no longer reads (the Doc was
    # edited after it) does not count: the form goes back to To rule,
    # flagged, and merging waits for a new ruling. The held ruling stays
    # in the database until then, so the page can say what it was.
    row["ruling_stale"] = None
    if (row["ruling"] and row["current"] is not None
            and row["current"] != row["ruling"]["seen"]):
        row["ruling_stale"] = row["ruling"]
        row["ruling"] = None
    # The card's diff: the old text against what lands if merged now.
    ruling = row["ruling"] or {}
    shown = (ruling.get("text") if ruling.get("verdict") == "edit"
             else None) or row["current"] or row["proposed"]
    if ruling.get("verdict") == "delete":
        shown = ruling.get("keep") or ""
    row["segments"] = word_diff(row["old"], shown) if row["old"] else []
    # A widened edit (it changed words around the span too) is the whole
    # passage: its diff runs over the whole old passage, and the card shows
    # no separate prefix or suffix.
    row["widened"] = bool(ruling.get("verdict") in ("edit", "delete")
                          and ruling.get("context"))
    if row["widened"]:
        ctx = ruling["context"]
        row["segments"] = word_diff(ctx["head"] + row["old"] + ctx["tail"], shown)
    return row


def _diff_sides(view: dict) -> dict:
    """The two sides `doc diff` prints, from a `doc_three_way` view."""
    rel = view["relpath"]
    if view.get("base") is None:
        return {"base_found": False, "doc": "", "local": "",
                "note": f"no pushed base is on record for {rel}, so the "
                        f"sides cannot be told apart here; run "
                        f"'authorlm doc diff {rel}' and settle by hand"}
    return {"base_found": True,
            "doc": gdocs.unified(view["base"], view["doc"],
                                 f"base/{rel}", f"doc/{rel}"),
            "local": gdocs.unified(view["base"], view["local"],
                                   f"base/{rel}", f"local/{rel}")}


def _in_reading_order(root: Path, rels: set[str]) -> list[str]:
    """`rels` as the book is read (`structure.reading_order` over
    `toc.toml`); a file the table of contents does not place goes last,
    alphabetically."""
    files = dict.fromkeys(rels, "")
    toc = root / structure.TOC_FILENAME
    text = toc.read_text(encoding="utf-8") if toc.exists() else ""
    tree = [name for name, _ in structure.parse_toc_tree(text)]
    if tree:
        # The toc's own entries decide. `reading_order` over this subset
        # would fall back to scanning the toc's lines for names when no
        # listed file is an entry, and place an unlisted file by a mention.
        outside = structure.toc_outside(text)
        at = {name: i for i, name in enumerate(tree)
              if not structure.is_outside(name, outside)}
    else:
        if text:
            files[structure.TOC_FILENAME] = text
        order, unlisted = structure.reading_order(files)
        at = {name: i for i, name in enumerate(order) if name not in unlisted}
    return sorted(rels, key=lambda rel: (at.get(rel, len(at)), rel))


def listing(db: Database, manuscript: dict, service, docs_service) -> dict:
    """Every open form, by file, as the Doc holds it now, and every file
    changed on both sides (Conflicts), forms or not. Files come in reading
    order, and a file's forms as they sit in its tab; a form the tab no
    longer holds goes last, in staging order. Read-only: one
    export of the master Doc (`gdocs.read_manuscript`), and for a file in
    conflict its three-way view and its cards (`conflict_view`). No
    Google call when the manuscript has no master Doc."""
    groups = open_threads(db, manuscript)
    links = gdocs.doc_status(db, manuscript)
    master = links.get("_master_id")
    out: dict[str, Any] = {"doc_url": gdocs.tab_url(master) if master else None,
                           "files": [], "total": 0, "conflicts": 0}
    if not master:
        return out
    read = gdocs.read_manuscript(db, manuscript, service, docs_service)
    root = Path(manuscript["path"])
    in_conflict = {rel for rel, e in read["files"].items()
                   if e.get("state") == "conflict"}
    for rel in _in_reading_order(root, set(groups) | in_conflict):
        threads = groups.get(rel, [])
        entry = read["files"].get(rel) or {}
        marked = entry.get("marked")
        # Paired in staging order (the pairing depends on it), shown in
        # the tab's order; the sort is stable, so unfound forms keep theirs.
        pairs = (api.pair_external_forms(
            marked, threads,
            api.foreign_records(db, manuscript["id"], rel, threads))
            if marked else {})
        threads = sorted(threads, key=lambda t: (
            t["id"] not in pairs, pairs.get(t["id"], {}).get("start", 0)))
        path = root / rel
        local = path.read_text(encoding="utf-8") if path.exists() else ""
        rows = _ruled_neighbours([_form_row(t, pairs.get(t["id"]), marked, local)
                                  for t in threads])
        tab = (links.get(rel) or {}).get("tab_id") if isinstance(
            links.get(rel), dict) else None
        others = _other_forms(db, manuscript, rel)
        state = entry.get("state") or "missing"
        info: dict[str, Any] = {
            "file": rel, "url": gdocs.tab_url(master, tab) if master else None,
            "state": state, "count": len(rows), "forms": rows,
            # When the author's push last landed this tab (`gdocs.pushed_at`).
            "pushed_at": gdocs.pushed_at(db, manuscript, [rel]),
            "origins": sorted({r["origin"] for r in rows}),
            "others": others,
            "undecided": sum(1 for r in rows if r["found"] and not r["ruling"]),
            # Forms the tab no longer holds (all of them when the tab was
            # not found): the page lists these under Invalid, not To rule.
            "invalid": sum(1 for r in rows if not r["found"]),
            # Staging goes in beside open forms (`gdocs.in_place_view`);
            # only a paragraph that already holds one waits.
            "blocking": (f"This tab has {len(rows)} open form(s)"
                         + (" and other producers' forms ("
                            + ", ".join(f"{n} {o}" for o, n in others.items())
                            + ")" if others else "")
                         + ". New forms go in beside them, except on a "
                           "paragraph that already holds one; the tab "
                           "cannot be pushed or pulled until they are "
                           "merged.")
            if rows else ""}
        if state == "conflict":
            try:
                view = gdocs.doc_three_way(db, manuscript, rel, service,
                                           docs_service)
                info["diff"] = _diff_sides(view)
                info["conflict"] = conflict_view(db, manuscript, rel, view)
            except LookupError as err:
                info["diff"] = {"base_found": False, "doc": "", "local": "",
                                "note": str(err)}
                info["conflict"] = {"key": None, "base_found": False,
                                    "note": str(err), "regions": [],
                                    "decided": 0, "held": None,
                                    "ready": False}
            out["conflicts"] += 1
        out["files"].append(info)
        out["total"] += len(rows)
    return out


# ----------------------------------------------------------------- ruling

def _span_of_passage(text: str, prefix: str, suffix: str
                     ) -> tuple[str, dict | None]:
    """The form's own words out of an edit of its whole passage: `text`
    with the passage's unchanged `prefix` and `suffix` taken off, and None.
    An edit that also changes words before or after the span (author's ask
    2026-11-21) widens the form to the whole passage: the words are the
    whole new passage, and the context {head, tail} it replaces besides the
    span is returned, for the merge to take out once the form has landed."""
    head, tail = prefix.lstrip(), suffix.rstrip()
    if text.startswith(head):
        rest = text[len(head):]
        if rest.endswith(tail):
            return (rest[:len(rest) - len(tail)] if tail else rest), None
    return text, {"head": head, "tail": tail}


def _overlapping_form(db: Database, thread: dict, context: dict) -> str | None:
    """The old words of another open form of the same file that lie in the
    passage a widened edit rewrites, or None. Such an edit is turned down:
    its words would overwrite that form's span."""
    rows = db.all("SELECT id, proposed_old FROM doc_threads WHERE "
                  "manuscript_id = ? AND file = ? AND state = 'written' "
                  "AND id != ?", (thread["manuscript_id"], thread["file"],
                                  thread["id"]))
    for row in rows:
        old = row["proposed_old"] or ""
        if old and (old in context["head"] or old in context["tail"]):
            return old
    return None


def decide(db: Database, manuscript: dict, thread_id: str, verdict: str,
           seen: str | None, text: str | None = None,
           prefix: str | None = None, suffix: str | None = None) -> dict:
    """Hold a ruling on one open form until its file is merged. `verdict`
    is accept, edit or decline, or clear to take a ruling back. `seen` is
    the green half as the page showed it; merging stops if the tab no
    longer reads so. An edit's `text` is free of the form markers; a line
    break in it splits the paragraph in two. When `prefix` and `suffix` are given, `text` is
    the whole passage the card showed (prefix, new words, suffix), and the
    form's new words are what lies between them. Nothing is written to the
    Doc or the file."""
    row = db.one("SELECT * FROM doc_threads WHERE id = ? AND manuscript_id = ?",
                 (thread_id, manuscript["id"]))
    if row is None or row["origin_type"] not in PRODUCERS:
        raise LookupError(f"no open form {thread_id} on this manuscript")
    thread = dict(row)
    if thread["state"] != "written":
        raise ValueError(f"form {thread_id} is no longer open "
                         f"(it is {thread['state']}); refresh the page")
    meta = _meta(thread)
    if verdict == "clear":
        meta.pop(RULING_KEY, None)
        db.update("doc_threads", thread_id, {"metadata": json.dumps(meta)})
        return {"id": thread_id, "ruling": None}
    if verdict not in VERDICTS:
        raise ValueError(f"a ruling is one of {', '.join(VERDICTS)} or clear")
    if seen is None:
        raise ValueError("this form is not in the tab, so the tab decides it "
                         "at merge; it takes no ruling here")
    context = None
    if verdict == "edit" and meta.get("strip"):
        # A comic strip's line: only the balloon's words change (`comic`).
        if "\n" in (text or "").strip():
            raise ValueError("a balloon's words stay on one line; to add a "
                             "line, use the strip editor")
        words = (text or "").strip()
        if prefix is not None or suffix is not None:
            words, widened = _span_of_passage(words, prefix or "", suffix or "")
            if widened:
                raise ValueError("only the balloon's words can change here; "
                                 "the speaker and the rest of the line stay")
        if not words.strip():
            raise ValueError("a balloon needs words; to drop the line, Decline "
                             "this form and delete the line in the strip "
                             "editor")
    if verdict == "edit":
        text = (text or "").strip()
        # A line break the author types splits the paragraph: each break
        # becomes one blank line, and the form lands as several paragraphs
        # (the grammar's split, F21). (owner)
        text = re.sub(r"[ \t]*\n\s*", "\n\n", text)
        if not text.strip() or (prefix is not None or suffix is not None) and \
                not _span_of_passage(text, prefix or "", suffix or "")[0].strip():
            # Nothing left where the form stood: a deletion (`_deletion`).
            ruling = _deletion(thread, seen, text, prefix or "", suffix or "")
            if ruling.get("context"):
                other = _overlapping_form(db, thread, ruling["context"])
                if other:
                    raise ValueError(
                        "the deletion takes out words of another open form "
                        f"in this paragraph (“{clamp(other)}”); rule on that "
                        "form first")
            return _hold(db, thread_id, meta, ruling)
        if prefix is not None or suffix is not None:
            text, context = _span_of_passage(text, prefix or "", suffix or "")
            if context:
                other = _overlapping_form(db, thread, context)
                if other:
                    raise ValueError(
                        "the edit changes words of another open form in this "
                        f"paragraph (“{clamp(other)}”); rule on that form "
                        "first, or keep this edit to this form's own words")
        form_grammar.assert_no_pending_markers("", text)
        if text == seen:
            verdict = "accept"
        elif (thread["origin_type"] == api.LENS_ORIGIN
              and not thread.get("proposed_old")):
            raise ValueError("a lens judgment is kept or declined as it "
                             "stands; to say it otherwise, Decline it and "
                             "write your own")
    ruling = {"verdict": verdict, "seen": seen, "at": now_iso(),
              "text": text if verdict == "edit" else None}
    if verdict == "edit" and context:
        ruling["context"] = context
    return _hold(db, thread_id, meta, ruling)


def _hold(db: Database, thread_id: str, meta: dict, ruling: dict) -> dict:
    meta[RULING_KEY] = ruling
    db.update("doc_threads", thread_id, {"metadata": json.dumps(meta)})
    return {"id": thread_id, "ruling": ruling}


def _deletion(thread: dict, seen: str, text: str, prefix: str,
              suffix: str) -> dict:
    """The ruling for an edit that leaves no words where the form stood:
    the form's old words go, and with them whatever of the passage around
    them the author also cleared (all of it, when the box was emptied).
    The tab cannot say this (an emptied green half declines), so merge
    declines the form, which leaves its old words in the file, then takes
    `context.head + old + context.tail` out, leaving `keep`
    (`_take_out_deletions`). A form that adds a paragraph has no old words:
    emptying it is declining it."""
    old = thread.get("proposed_old") or ""
    if not old.strip():
        return {"verdict": "decline", "seen": seen, "at": now_iso(),
                "text": None}
    head, tail = prefix.lstrip(), suffix.rstrip()
    return {"verdict": "delete", "seen": seen, "at": now_iso(), "text": "",
            "old": old, "context": {"head": head, "tail": tail},
            "keep": text.strip()}


def _landing_text(ruling: dict) -> str:
    """What a ruling puts in the form's green half: the text as seen for an
    acceptance, the author's for an edit, nothing for a decline."""
    if ruling["verdict"] in ("decline", "delete"):
        return ""
    if ruling["verdict"] == "edit":
        return ruling["text"]
    return ruling["seen"]


# ----------------------------------------------------------------- merging

def _embed_lines(text: str) -> list[str]:
    return [ln for ln in text.split("\n") if EMBED_LINE.match(ln)]


def older_version_of(db: Database, manuscript: dict, rel: str, doc: str,
                     local: str) -> int | None:
    """The version number of an earlier snapshot of `rel` that the Doc's
    text is, when it is not the local file's text: the tab is then behind
    the file, not ahead of it. None when the Doc's text is no earlier
    version."""
    target = gdocs.text_hash(doc)
    if target == gdocs.text_hash(local):
        return None
    from . import revisions

    # Newest first; equal hashes are equal texts, so each distinct text is
    # read and tried once, and the newest version holding it answers.
    tried: set[str] = set()
    for version_no, digest in revisions.file_history(db, manuscript["id"],
                                                     rel):
        if digest in tried:
            continue
        tried.add(digest)
        raw = revisions.text_of(db, digest)
        if not raw:
            continue
        normalized = normalize_markdown(raw)
        for text in (strip_embed_lines(normalized), normalized,
                     strip_embed_lines(raw), raw):
            if gdocs.text_hash(text) == target:
                return version_no
    return None


def keep_embeds(before: str, after: str, root: Path
                ) -> tuple[str, list[str], list[str]]:
    """`after` with every illustration embed line of `before` it lost put
    back: under its tag (`illus.reembed`, the pick `before` made), else
    right after the line that preceded it in `before`. Returns (text, the
    lines put back, the lines that found no place)."""
    from .illus import capture_embeds, reembed

    def lost_from(text: str) -> list[str]:
        have = _embed_lines(text)
        return [ln for ln in _embed_lines(before) if ln not in have]

    lost = lost_from(after)
    if not lost:
        return after, [], []
    text = reembed(after, root, capture_embeds(before))
    lines = text.split("\n")
    old = before.split("\n")
    for line in lost_from(text):
        at = old.index(line)
        prev = next((old[i] for i in range(at - 1, -1, -1)
                     if old[i].strip()), None)
        if prev is not None and prev in lines:
            lines.insert(lines.index(prev) + 1, line)
    text = "\n".join(lines)
    missing = lost_from(text)
    return text, [ln for ln in lost if ln not in missing], missing


def merge(db: Database, manuscript: dict, file: str, service, docs_service,
          config: dict | None = None) -> dict:
    """Land one file's ruled forms (see the module docstring for the
    steps). Returns {file, stopped, message, accepted, modified, declined,
    warnings, pushed, url}; `stopped` names why nothing landed (conflict,
    undecided, changed, strip, stale, pull, resolve) and is None when it did. A
    conflict also carries `diff`, the two sides of `doc diff`."""
    rel = file
    retire_superseded(db, manuscript, rel, lambda: (service, docs_service))
    threads = open_threads(db, manuscript, rel).get(rel, [])
    links = gdocs.doc_status(db, manuscript)
    tab = (links.get(rel) or {}).get("tab_id") if isinstance(
        links.get(rel), dict) else None
    result: dict[str, Any] = {
        "file": rel, "stopped": None, "message": "", "accepted": 0,
        "modified": 0, "declined": 0, "warnings": [], "pushed": False,
        "url": gdocs.tab_url(links.get("_master_id"), tab)
        if links.get("_master_id") else None}

    def stop(why: str, message: str, **extra: Any) -> dict:
        result.update(stopped=why, message=message, **extra)
        return result

    if not threads:
        return stop("none", "nothing to merge: its forms were already "
                    "resolved elsewhere")
    view = gdocs.doc_three_way(db, manuscript, rel, service, docs_service)
    if view["state"] == "conflict":
        return stop("conflict",
                    f"{rel} changed both in the file and in its tab since the "
                    f"last push. Nothing was pulled, landed or pushed. Compare "
                    f"the two sides under Conflicts.",
                    diff=_diff_sides(view))

    pairs = api.pair_external_forms(
        view["tab"], threads,
        api.foreign_records(db, manuscript["id"], rel, threads))
    undecided = [t for t in threads if t["id"] in pairs and not ruling_of(t)]
    if undecided:
        return stop("undecided",
                    f"{len(undecided)} form(s) in {rel} have no ruling yet: "
                    + "; ".join("«" + clamp(t.get("proposed_old")
                                                  or t["proposed_new"]) + "»"
                                for t in undecided)
                    + ". Merging lands every form in the tab, so rule on each "
                      "first.")
    moved = [t for t in threads if t["id"] in pairs
             and pairs[t["id"]]["new"] != ruling_of(t)["seen"]]
    if moved:
        return stop("changed",
                    f"{len(moved)} form(s) in {rel} read differently in the "
                    f"Doc than when you ruled on them: "
                    + "; ".join("«" + clamp(pairs[t["id"]]["new"]) + "»"
                                for t in moved)
                    + ". Refresh and rule on them again.")

    path = Path(manuscript["path"]) / rel
    before = path.read_text(encoding="utf-8") if path.exists() else ""
    change = _strip_change(before, view["tab"], threads, pairs)
    if change:
        return stop("strip", comic.shape_message(rel, change))
    if view["state"] == "doc_ahead":
        version = older_version_of(db, manuscript, rel, view["doc"],
                                   view["local"])
        if version is not None:
            return stop("stale",
                        f"{rel}'s tab holds an older text of the file "
                        f"(version {version}), not a new edit; pulling it "
                        f"would undo what the file gained since. Nothing was "
                        f"pulled or landed. Run 'authorlm doc diff {rel}' and "
                        f"bring the tab up to the file before merging.")
        report = gdocs.pull_doc(db, manuscript, rel, service=service,
                                docs_service=docs_service)
        if rel in report.get("conflicts", []) or rel in report.get(
                "missing", []):
            return stop("pull", f"the pull of {rel} did not come down "
                                f"cleanly ({', '.join(k for k in ('conflicts', 'missing') if rel in report.get(k, []))}); "
                                f"nothing was landed")
        with contextlib.redirect_stdout(io.StringIO()):
            api.collect(db, manuscript, config or {}, source="forms-page-pull")
        if rel in report.get("changed", []):
            result["warnings"].append(
                f"{rel} was edited in the Doc since the last push; that edit "
                f"was pulled into the file first.")

    by_origin: dict[tuple[str, str], list[dict]] = {}
    for t in threads:
        # One `lens resolve` lands every lens's forms in the file at once.
        key = ((api.LENS_ORIGIN, "lens") if t["origin_type"] == api.LENS_ORIGIN
               else (t["origin_type"], t["origin"]))
        by_origin.setdefault(key, []).append(t)

    def has_cut(entry) -> bool:
        return any((loads(t.get("metadata"), {}) or {}).get("cut")
                   for t in entry[1])
    # A cut lands only once no other caller's form is in the tab, so a
    # caller with one out goes last (`api.resolve_revisions`).
    for (producer, origin), group in sorted(by_origin.items(), key=has_cut):
        rulings = {t["id"]: _landing_text(ruling_of(t)) for t in group
                   if t["id"] in pairs}
        if producer == api.FILTER_ORIGIN:
            done = _land_filter(db, manuscript, rel, origin, rulings,
                                service, docs_service, config)
        elif producer == api.LENS_ORIGIN:
            done = _land_lens(db, manuscript, rel, rulings,
                              service, docs_service, config)
        else:
            done = api.resolve_revisions(db, manuscript, rel, origin,
                                         service, docs_service, config,
                                         rulings=rulings)
        result["warnings"] += done.get("warnings") or []
        if not done.get("landed"):
            return stop("resolve",
                        f"the {origin} forms in {rel} did not land "
                        f"(state {done.get('state')}); see the warnings")
        for k in ("accepted", "modified", "declined"):
            result[k] += done.get(k) or 0

    unwidened = _take_out_widened_context(path, threads, pairs)
    undeleted, dangling = _take_out_deletions(path, threads, pairs)
    if dangling:
        result["warnings"].append(
            "a deleted passage defined footnote(s) the text still points to: "
            + ", ".join(dangling) + "; take out the marker or the note's "
            "other use (lint lists it)")
    unwidened += undeleted
    if unwidened:
        result["warnings"].append(
            f"{len(unwidened)} edit(s) that changed words around their form "
            f"landed, but the old surrounding words could not be found to "
            f"take out, so nothing was pushed; fix the passage by hand: "
            + "; ".join("«" + clamp(t) + "»" for t in unwidened))
        result["message"] = f"{rel}: landed, but a widened edit needs a hand fix"
        return result

    after = path.read_text(encoding="utf-8") if path.exists() else ""
    kept, put_back, missing = keep_embeds(before, after,
                                          Path(manuscript["path"]))
    if put_back:
        path.write_text(kept, encoding="utf-8")
        result["warnings"].append(
            f"{len(put_back)} illustration line(s) the landing dropped were "
            f"put back in {rel}: " + "; ".join(put_back))
    if missing:
        result["warnings"].append(
            f"{len(missing)} illustration line(s) are gone from {rel} and "
            f"could not be put back, so nothing was pushed; restore them "
            f"from the file's version history: " + "; ".join(missing))
        result["message"] = f"{rel}: landed, but illustration lines are missing"
        return result

    pending = gdocs.forms_pending(db, manuscript["id"], rel)
    if pending:
        result["warnings"].append(
            f"not pushed: {rel}'s tab still carries {pending} forms, which "
            f"are settled by their own resolve.")
    elif gdocs.unchanged_since_push(db, manuscript, rel):
        result["pushed"] = True
    else:
        try:
            gdocs.push_doc(db, manuscript, rel, service=service,
                           docs_service=docs_service, guard=True)
            result["pushed"] = True
        except Exception as err:  # noqa: BLE001 — the guard and Google's errors
            result["warnings"].append(f"not pushed: {err}")
    result["message"] = (f"{rel}: {result['accepted']} accepted, "
                         f"{result['modified']} modified, "
                         f"{result['declined']} declined"
                         + ("" if result["pushed"] else "; the tab was not "
                            "brought up to the file"))
    return result


def _strip_change(local: str, tab: str, threads: list[dict],
                  pairs: dict) -> str | None:
    """For a comic strip, what merging would change about its lines
    (`comic.shape_change`): the tab as it would land (each ruled form as its
    ruling, every other form as its old words, any edit made in the tab
    outside the forms as it stands) against the file. None for a file that
    is not a strip, or one whose lines all stay."""
    if not comic.is_strip_text(local):
        return None
    landing = {pairs[t["id"]]["start"]: _landing_text(ruling_of(t))
               for t in threads if t["id"] in pairs and ruling_of(t)}
    text = tab
    for f in sorted(form_grammar.pending_forms(tab), key=lambda f: f["start"],
                    reverse=True):
        new = landing.get(f["start"]) if f["kind"] == "replace" else None
        text = text[:f["start"]] + (new or f["old"]) + text[f["end"]:]
    return comic.shape_change(local, text)


def _take_out_widened_context(path: Path, threads: list[dict],
                              pairs: dict) -> list[str]:
    """A widened edit lands as the whole new passage in place of the span,
    so the file reads head + passage + tail; leave the passage alone.
    Returns the passages whose old surroundings were not found."""
    widened = [ruling_of(t) for t in threads if t["id"] in pairs
               and ruling_of(t) and (ruling_of(t).get("context"))
               and ruling_of(t)["verdict"] == "edit"]
    if not widened or not path.exists():
        return []
    text = path.read_text(encoding="utf-8")
    lost = []
    for ruling in widened:
        ctx, passage = ruling["context"], ruling["text"]
        needle = ctx["head"] + passage + ctx["tail"]
        if needle in text:
            text = text.replace(needle, passage, 1)
        else:
            lost.append(passage)
    path.write_text(text, encoding="utf-8")
    return lost


FOOTNOTE_DEF = re.compile(r"\[\^([^\]\s]+)\]:")


def _take_out_deletions(path: Path, threads: list[dict],
                        pairs: dict) -> tuple[list[str], list[str]]:
    """Each deletion ruling (`_deletion`): its form was declined, so the
    file holds head + old + tail; that passage gives way to `keep`, and a
    paragraph left empty goes with its blank line. Returns the passages
    not found (nothing is taken out for them) and the footnotes a deleted
    passage defined that the text still marks."""
    rulings = [ruling_of(t) for t in threads if t["id"] in pairs
               and (ruling_of(t) or {}).get("verdict") == "delete"]
    if not rulings or not path.exists():
        return [], []
    text = path.read_text(encoding="utf-8")
    lost, dangling = [], []
    for r in rulings:
        ctx = r.get("context") or {}
        needle = ctx.get("head", "") + r["old"] + ctx.get("tail", "")
        i = text.find(needle)
        if i < 0:
            lost.append(needle)
            continue
        keep = r.get("keep") or ""
        left, right = text[:i], text[i + len(needle):]
        if keep:
            text = left + keep + right
        else:
            l2, r2 = left.rstrip("\n"), right.lstrip("\n")
            gap = "\n\n" if l2 and r2 else ""
            text = l2 + gap + r2 if l2 or r2 else ""
            if right.endswith("\n") and not text.endswith("\n"):
                text += "\n"
        for name in FOOTNOTE_DEF.findall(needle):
            if f"[^{name}]" in text and f"[^{name}]:" not in text:
                dangling.append(f"[^{name}]")
    path.write_text(text, encoding="utf-8")
    return lost, dangling


def _land_filter(db: Database, manuscript: dict, rel: str, name: str,
                 rulings: dict[str, str], service, docs_service,
                 config: dict | None) -> dict:
    """One filter run's forms in `rel`, landed by `filter resolve` (the
    tab read back: untouched accepts, an emptied green half declines, a
    rewording is the author's), with the page's rulings typed in first.
    The same shape as `resolve_revisions`' result; the push is merge's."""
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            done = api.filter_resolve(
                db, manuscript, config or {}, rel, name=name,
                services=lambda: (service, docs_service), rulings=rulings)
    except (LookupError, ValueError) as err:
        return {"landed": False, "state": "filter", "warnings": [str(err)]}
    modified = len(done.get("diffs") or [])
    return {"landed": True, "warnings": done.get("warnings") or [],
            "accepted": done["accepted"] - modified, "modified": modified,
            "declined": done["declined"]}


def _land_lens(db: Database, manuscript: dict, rel: str,
               rulings: dict[str, str], service, docs_service,
               config: dict | None) -> dict:
    """Every lens form in `rel`, landed by `lens resolve` (the tab read
    back: untouched accepts, an emptied green half declines, a rewording
    is the author's), with the page's rulings typed in first. Its own
    forms leave the tab in place; the push is merge's."""
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            done = api.lens_resolve(
                db, manuscript, config or {}, rel,
                services=lambda: (service, docs_service), rulings=rulings)
    except (LookupError, ValueError) as err:
        return {"landed": False, "state": "lens", "warnings": [str(err)]}
    modified = len(done.get("diffs") or [])
    return {"landed": True, "warnings": done.get("warnings") or [],
            "accepted": done["accepted"] - modified, "modified": modified,
            "declined": done["declined"]}


# --------------------------------------------------------------- conflicts
# A file changed both in the file and in its tab since the last push is
# settled here instead of by hand (`doc merge`, edit the markers, `doc
# pull --force`, copy, collect, `doc push`; done so on 2026-11-12). The
# two sides merge against the last pushed base (`gdocs.merge3`); a region
# only one side changed merges by itself, and each region both changed is
# a card: Keep mine, Keep the Doc's, Keep both, or Edit. Choices are held
# in the manuscript's metadata (`conflict_rulings`, by file, by region id)
# until the file lands, as form rulings are held on their threads.
#
# A region's id is the hash of its three texts, so a region that reads
# the same after a recompute keeps its choice, and one that changed is a
# new card. The whole conflict has a `key` (the hash of the three sides);
# landing takes the key the page showed and recomputes first: a side
# that moved since means a new state to look at, not a landing.

CONFLICT_KEY = "conflict_rulings"
CONFLICT_VERDICTS = ("mine", "doc", "both", "edit")


def _sides_key(local: str, base: str, doc: str) -> str:
    return gdocs.text_hash(local + "\x00" + base + "\x00" + doc)


def conflict_segments(local: str, base: str, doc: str
                      ) -> list[str | dict]:
    """The three-way merge of `local` and `doc` against `base`, as a list
    of clean text (str, already merged) and regions both sides changed
    ({id, local, base, doc}, each the region's lines with their line
    ends). Joining the clean parts with one choice per region gives the
    merged text."""
    merged, _ = gdocs.merge3(local, base, doc, diff3=True)
    out: list[str | dict] = []
    clean: list[str] = []
    region: dict | None = None
    side = ""
    seen: dict[str, int] = {}
    for line in merged.splitlines(keepends=True):
        bare = line.rstrip("\n")
        if region is None and bare == "<<<<<<< local":
            if clean:
                out.append("".join(clean))
                clean = []
            region = {"local": "", "base": "", "doc": ""}
            side = "local"
        elif region is not None and side == "local" and bare == "||||||| base":
            side = "base"
        elif region is not None and side in ("local", "base") \
                and bare == "=======":
            side = "doc"
        elif region is not None and side == "doc" and bare == ">>>>>>> doc":
            rid = _sides_key(region["local"], region["base"], region["doc"])
            seen[rid] = seen.get(rid, 0) + 1
            region["id"] = rid if seen[rid] == 1 else f"{rid}-{seen[rid]}"
            out.append(region)
            region = None
        elif region is not None:
            region[side] += line
        else:
            clean.append(line)
    if region is not None:  # an unterminated region: never guessed at
        raise LookupError("the three-way merge came back with an unclosed "
                          "region; settle this file with 'authorlm doc "
                          "merge' by hand")
    if clean:
        out.append("".join(clean))
    return out


def _touches_tag(*texts: str) -> bool:
    from .illus import parse_tag

    return any(parse_tag(ln) for t in texts for ln in t.split("\n"))


def _wrap_like(text: str, like: str) -> str:
    """`text` with the blank lines `like` had before and after it, so a
    choice sits in the merged text as the region did."""
    body = like.strip("\n")
    if not body:
        return text.strip("\n") + "\n"
    lead = like[:len(like) - len(like.lstrip("\n"))]
    trail = like[len(like.rstrip("\n")):] or "\n"
    return lead + text.strip("\n") + trail


def region_text(region: dict, ruling: dict) -> str:
    """What one choice puts in place of a region."""
    verdict = ruling["verdict"]
    mine, doc = region["local"], region["doc"]
    if verdict == "mine":
        return mine
    if verdict == "doc":
        return doc
    if verdict == "both":
        if not mine.strip():
            return doc
        if not doc.strip():
            return mine
        return mine.rstrip("\n") + "\n\n" + doc.lstrip("\n")
    like = mine if mine.strip() else doc
    return _wrap_like(ruling.get("text") or "", like)


def _held_rulings(db: Database, manuscript: dict, rel: str) -> dict:
    return dict((gdocs._read_metadata(db, manuscript).get(CONFLICT_KEY)
                 or {}).get(rel) or {})


def _forms_out(db: Database, manuscript: dict, rel: str) -> str | None:
    """Why a conflict cannot land yet: forms are out in its tab (one
    producer at a time). None when it can."""
    n = len(open_threads(db, manuscript, rel).get(rel, []))
    others = _other_forms(db, manuscript, rel)
    if not n and not others:
        return None
    parts = ([f"{n} open form{'s' if n != 1 else ''}"] if n else []) + [
        f"{k} {o} form{'s' if k != 1 else ''}" for o, k in others.items()]
    return (f"This tab still has {' and '.join(parts)} out. One change lands "
            f"on a tab at a time, so this conflict can be settled here but "
            f"lands only once those forms are merged.")


def conflict_view(db: Database, manuscript: dict, rel: str, view: dict
                  ) -> dict:
    """The page's Conflicts entry for one file, from its `doc_three_way`
    view: {key, base_found, note, regions: [{id, local, doc, base,
    illustration, ruling}], decided, held, ready}. `held` says why it
    cannot land (forms out); `ready` is every card decided and nothing
    held."""
    out: dict[str, Any] = {"key": None, "base_found": False, "note": "",
                           "regions": [], "decided": 0,
                           "held": _forms_out(db, manuscript, rel),
                           "ready": False}
    if view.get("base") is None:
        out["note"] = (f"No pushed base is on record for {rel}, so the two "
                       f"sides cannot be told apart here. Run 'authorlm doc "
                       f"diff {rel}' and settle it by hand.")
        return out
    local, base, doc = view["local"], view["base"], view["doc"]
    rulings = _held_rulings(db, manuscript, rel)
    out.update(key=_sides_key(local, base, doc), base_found=True)
    for seg in conflict_segments(local, base, doc):
        if isinstance(seg, str):
            continue
        ruling = rulings.get(seg["id"])
        out["regions"].append({
            "id": seg["id"], "local": seg["local"].strip("\n"),
            "doc": seg["doc"].strip("\n"), "base": seg["base"].strip("\n"),
            "illustration": _touches_tag(seg["local"], seg["doc"],
                                         seg["base"]),
            "ruling": ruling})
    out["decided"] = sum(1 for r in out["regions"] if r["ruling"])
    out["ready"] = (out["decided"] == len(out["regions"])
                    and not out["held"])
    return out


def settle(db: Database, manuscript: dict, file: str, region: str,
           verdict: str, text: str | None = None) -> dict:
    """Hold a choice on one conflict card until the file lands: mine,
    doc, both, or edit (with `text`, the region as the author wants it;
    paragraphs separated by blank lines), or clear to take it back.
    Nothing is written to the Doc or the file."""
    if not file or not region:
        raise ValueError("a choice names its file and its card")
    meta = gdocs._mapping(db, manuscript)
    held = meta.setdefault(CONFLICT_KEY, {})
    mine = held.setdefault(file, {})
    if verdict == "clear":
        mine.pop(region, None)
        if not mine:
            held.pop(file, None)
        gdocs._save_mapping(db, manuscript, meta)
        return {"file": file, "region": region, "ruling": None}
    if verdict not in CONFLICT_VERDICTS:
        raise ValueError(f"a choice is one of {', '.join(CONFLICT_VERDICTS)} "
                         f"or clear")
    if verdict == "edit":
        text = "\n".join(ln.rstrip() for ln in (text or "").split("\n")
                         ).strip("\n")
        if not text.strip():
            raise ValueError("an edit needs text; to keep one side as it "
                             "is, choose that side")
        form_grammar.assert_no_pending_markers("", text)
        if any(ln.startswith(("<<<<<<<", "=======", ">>>>>>>", "|||||||"))
               for ln in text.split("\n")):
            raise ValueError("the text still holds merge markers; take "
                             "them out")
    ruling = {"verdict": verdict, "at": now_iso(),
              "text": text if verdict == "edit" else None}
    mine[region] = ruling
    gdocs._save_mapping(db, manuscript, meta)
    return {"file": file, "region": region, "ruling": ruling}


def _clear_rulings(db: Database, manuscript: dict, rel: str) -> None:
    meta = gdocs._mapping(db, manuscript)
    if rel in (meta.get(CONFLICT_KEY) or {}):
        meta[CONFLICT_KEY].pop(rel, None)
        gdocs._save_mapping(db, manuscript, meta)


def land_conflict(db: Database, manuscript: dict, file: str, key: str | None,
                  service, docs_service, config: dict | None = None) -> dict:
    """Land one file's settled conflict: recompute the regions and stop
    (`moved`, with the new `conflict`) when either side changed since the
    page's `key`; then a forced pull (the Doc's text becomes the base;
    the file's text was collected first, so it stays in history), the
    merged text written with every picture line kept, collect, and the
    normal push (surgical when the tab carries comments or threads).
    Returns the merge result's shape with `kept` (counts per choice);
    `stopped` is forms, gone, nobase, moved, undecided, pictures, pull,
    or None when it landed."""
    rel = file
    links = gdocs.doc_status(db, manuscript)
    tab = (links.get(rel) or {}).get("tab_id") if isinstance(
        links.get(rel), dict) else None
    result: dict[str, Any] = {
        "file": rel, "stopped": None, "message": "", "conflict_landing": True,
        "accepted": 0, "modified": 0, "declined": 0,
        "kept": {v: 0 for v in CONFLICT_VERDICTS},
        "warnings": [], "pushed": False,
        "url": gdocs.tab_url(links.get("_master_id"), tab)
        if links.get("_master_id") else None}

    def stop(why: str, message: str, **extra: Any) -> dict:
        result.update(stopped=why, message=message, **extra)
        return result

    held = _forms_out(db, manuscript, rel)
    if held:
        return stop("forms", held + " Nothing was pulled or pushed.")
    view = gdocs.doc_three_way(db, manuscript, rel, service, docs_service)
    if view["state"] != "conflict":
        return stop("gone", f"{rel} is no longer changed on both sides "
                            f"(now: {view['state']}). Refresh the page.")
    info = conflict_view(db, manuscript, rel, view)
    if not info["base_found"]:
        return stop("nobase", info["note"], conflict=info)
    if key != info["key"]:
        return stop("moved", f"{rel} changed in the file or in its tab since "
                             f"these cards were shown. Here is the new "
                             f"state; check the cards and Merge again. "
                             f"Nothing was pulled or pushed.",
                    conflict=info)
    open_cards = [r for r in info["regions"] if not r["ruling"]]
    if open_cards:
        return stop("undecided", f"{len(open_cards)} card(s) in {rel} have "
                                 f"no choice yet.", conflict=info)

    rulings = _held_rulings(db, manuscript, rel)
    parts: list[str] = []
    for seg in conflict_segments(view["local"], view["base"], view["doc"]):
        if isinstance(seg, str):
            parts.append(seg)
        else:
            ruling = rulings[seg["id"]]
            result["kept"][ruling["verdict"]] += 1
            parts.append(region_text(seg, ruling))
    merged = normalize_markdown("".join(parts))

    root = Path(manuscript["path"])
    path = root / rel
    before = path.read_text(encoding="utf-8") if path.exists() else ""
    from .illus import capture_embeds, reembed
    final, _back, missing = keep_embeds(
        before, reembed(merged, root, capture_embeds(before)), root)
    if missing:
        return stop("pictures",
                    f"{len(missing)} picture line(s) of {rel} would find no "
                    f"place in the merged text (its tag is gone?): "
                    + "; ".join(missing) + ". Nothing was pulled or pushed; "
                    "keep the side that has the tag, or put the tag back "
                    "in an edit.", conflict=info)

    quiet = contextlib.redirect_stdout(io.StringIO())
    with quiet:
        # The file's own text goes into history before the pull covers it.
        api.collect(db, manuscript, config or {}, source="forms-page-conflict")
    report = gdocs.pull_doc(db, manuscript, rel, service=service,
                            docs_service=docs_service, force=True)
    landed_pull = rel in report.get("changed", []) or rel in report.get(
        "unchanged", [])
    if not landed_pull:
        why = [k for k in ("conflicts", "missing", "marked", "unterminated",
                           "sidecar_unparsable", "strip_unparsable")
               if rel in report.get(k, [])]
        return stop("pull", f"the forced pull of {rel} did not come down "
                            f"({', '.join(why) or 'no reason given'}); "
                            f"nothing was written or pushed")
    path.write_text(final, encoding="utf-8")
    with contextlib.redirect_stdout(io.StringIO()):
        api.collect(db, manuscript, config or {}, source="forms-page-conflict")
    _clear_rulings(db, manuscript, rel)
    if gdocs.unchanged_since_push(db, manuscript, rel):
        result["pushed"] = True
    else:
        try:
            gdocs.push_doc(db, manuscript, rel, service=service,
                           docs_service=docs_service, guard=True)
            result["pushed"] = True
        except Exception as err:  # noqa: BLE001 — the guard and Google's errors
            result["warnings"].append(f"not pushed: {err}")
    k = result["kept"]
    result["message"] = (f"{rel}: {len(info['regions'])} card(s) settled "
                         f"({k['mine']} kept mine, {k['doc']} kept the "
                         f"Doc's, {k['both']} kept both, {k['edit']} edited)"
                         + ("" if result["pushed"] else "; the tab was not "
                            "brought up to the file"))
    return result


# ----------------------------------------------------------------- transport

# ------------------------------------------------------------------ queue
# The page may press Merge on several tabs; the merges run one after
# another on a thread of this same web server, never side by side: each
# merge snapshots the whole manuscript and checks the whole Doc's
# revision, so two at once could interleave. The queue lives in the
# server's memory: a restart forgets what was waiting (nothing half-done
# is lost; a merge either lands and pushes or stops and says why).

_QUEUES: dict[tuple, dict] = {}
_QLOCK = threading.Lock()


def _queue(key: tuple) -> dict:
    return _QUEUES.setdefault(key, {"pending": [], "running": None,
                                    "results": {}, "thread": None})


def queue_status(key: tuple) -> dict:
    with _QLOCK:
        q = _queue(key)
        return {"pending": list(q["pending"]), "running": q["running"],
                "results": dict(q["results"])}


def _run_queue(key: tuple, run_one) -> None:
    while True:
        with _QLOCK:
            q = _queue(key)
            if not q["pending"]:
                q["running"] = None
                q["thread"] = None
                return
            file = q["pending"].pop(0)
            q["running"] = file
            fn = q.setdefault("calls", {}).pop(file, run_one)
            after = q.setdefault("after", {}).pop(file, [])
        try:
            result = fn(file)
        except Exception as err:  # noqa: BLE001 — reported on the page
            result = {"file": file, "stopped": "error",
                      "message": f"{type(err).__name__}: {err}",
                      "accepted": 0, "modified": 0, "declined": 0,
                      "warnings": [], "pushed": False, "url": None}
        if result.get("error"):
            result = {"file": file, "stopped": "error",
                      "message": result["error"], "accepted": 0,
                      "modified": 0, "declined": 0, "warnings": [],
                      "pushed": False, "url": None}
        with _QLOCK:
            q = _queue(key)
            q["results"][file] = result
            q["running"] = None
        for call in after:
            try:
                call(result)
            except Exception:  # noqa: BLE001 — the queue goes on; logged
                traceback.print_exc()


def enqueue(key: tuple, file: str, run_one, start: bool = True,
            after=None) -> dict:
    """Add `file` to the queue (once) and start the worker if it is idle.
    `run_one(file)` does one merge on the worker's thread. `after(result)`
    is called there when a merge that began after this call has ended: a
    file being merged at this moment is then queued once more, since that
    merge may have read its rulings already, and a file waiting to land its
    conflict is merged right after it lands."""
    with _QLOCK:
        q = _queue(key)
        if after is not None:
            q.setdefault("after", {}).setdefault(file, []).append(after)
        if (file != q["running"] or after is not None) \
                and file not in q["pending"]:
            q["pending"].append(file)
            q["results"].pop(file, None)
            # Each entry runs the call it was queued with (a forms merge
            # or a conflict landing), on the one worker.
            q.setdefault("calls", {})[file] = run_one
        elif after is not None and file in q["pending"]:
            calls = q.setdefault("calls", {})
            first = calls.get(file)
            if getattr(first, "conflict", False):
                calls[file] = _then(first, run_one)
        if start and q["thread"] is None:
            q["thread"] = threading.Thread(
                target=_run_queue, args=(key, run_one), daemon=True,
                name=f"merge-forms-{key[1]}")
            q["thread"].start()
    return queue_status(key)


def _then(first, second):
    """One queue call that runs `first`, and `second` when it landed."""
    def run_one(file: str) -> dict:
        result = first(file)
        if result.get("stopped") or result.get("error"):
            return result
        return second(file)
    return run_one


def merge_call(session, conflict: bool = False, seen_key: str | None = None):
    """The queue's `run_one` for a page session's manuscript: one file's
    merge (or, with `conflict`, the landing of its settled conflict) on the
    worker's own thread, with its own database connection."""
    def run_one(file: str) -> dict:
        db = session._thread_db()
        config, service, docs_service = session._doc_services()
        try:
            if conflict:
                return land_conflict(db, session.manuscript, file, seen_key,
                                     service, docs_service, config)
            return merge(db, session.manuscript, file, service, docs_service,
                         config)
        finally:
            # A merge changes the tab and the forms: read again.
            kick((session.workspace, session.manuscript["name"]))
    run_one.conflict = conflict     # `enqueue` merges after it, not instead
    return run_one


# --------------------------------------------------------------- accept all

def accept_all(db: Database, manuscript: dict, file: str,
               forms: list[dict]) -> dict:
    """Accept every form the page showed under To rule in `file`, each
    through `decide` as a single Accept is: `forms` is [{id, seen}], `seen`
    the green half as the page showed it. Nothing is merged. A form that
    no longer takes a ruling (merged meanwhile, not in the tab) is named
    under `errors`; the rest are still ruled."""
    ruled: dict[str, dict] = {}
    errors: dict[str, str] = {}
    for f in forms:
        tid = str(f.get("id") or "")
        row = db.one("SELECT file FROM doc_threads WHERE id = ? AND "
                     "manuscript_id = ?", (tid, manuscript["id"]))
        if row is None or row["file"] != file:
            errors[tid] = f"no open form {tid} in {file}"
            continue
        try:
            ruled[tid] = decide(db, manuscript, tid, "accept",
                                f.get("seen"))["ruling"]
        except (LookupError, ValueError) as err:
            errors[tid] = str(err)
    return {"file": file, "accepted": len(ruled), "rulings": ruled,
            "errors": errors}


# ------------------------------------------------------- cached listing
# Reading the forms means exporting the whole master Doc: seconds. So the
# server keeps the last listing per manuscript and a background thread
# reads it again about once a minute, at once when kicked (after a merge
# here, or when asked by the page), and within seconds when the database
# shows forms pushed or settled by another process (`filter push`,
# `revise stage`, a CLI resolve): `_fingerprint` is a local query, no
# Google call. The page gets the cache at once with its age. A ruling
# made since the read is laid over the cache on every read
# (`_overlay`), so rulings never wait for Google.

REFRESH_EVERY = 60.0   # seconds between background reads of the Doc
WATCH_EVERY = 5.0      # seconds between the database's cheap checks
_CACHE: dict[tuple, dict] = {}
_CLOCK = threading.Lock()


def _entry(key: tuple) -> dict:
    with _CLOCK:
        return _CACHE.setdefault(key, {
            "data": None, "at": None, "mono": 0.0, "fp": None,
            "error": None, "refreshing": False, "thread": None,
            "kick": threading.Event()})


def _fingerprint(db: Database, manuscript: dict) -> str:
    """What the listing depends on locally: the threads' states and
    files, and the tabs' push stamps. Rulings are left out (laid over)."""
    rows = db.all("SELECT state, file, COUNT(*) AS n, MAX(created_at) AS c "
                  "FROM doc_threads WHERE manuscript_id = ? "
                  "GROUP BY state, file ORDER BY state, file",
                  (manuscript["id"],))
    stamps = {k: v.get("pushed_at") for k, v in
              gdocs.doc_status(db, manuscript).items() if isinstance(v, dict)}
    return json.dumps([[tuple(r) for r in rows], stamps], sort_keys=True,
                      default=str)


def _read_listing(session, db: Database, manuscript: dict) -> dict:
    if not gdocs.doc_status(db, manuscript).get("_master_id"):
        return listing(db, manuscript, None, None)
    _config, service, docs_service = session._doc_services()
    return listing(db, manuscript, service, docs_service)


def _store(key: tuple, data: dict, db: Database, manuscript: dict) -> dict:
    e = _entry(key)
    fp = _fingerprint(db, manuscript)
    with _CLOCK:
        e.update(data=data, at=now_iso(), mono=time.monotonic(), fp=fp,
                 error=None)
    return data


def _overlay(db: Database, manuscript: dict, data: dict) -> dict:
    """The cached listing with each form's ruling as held now; a form
    merged or withdrawn since the read is left out."""
    out = json.loads(json.dumps(data))
    ids = [f["id"] for g in out["files"] for f in g["forms"]]
    now: dict[str, dict] = {}
    for i in range(0, len(ids), 500):
        part = ids[i:i + 500]
        for r in db.all("SELECT id, state, metadata FROM doc_threads WHERE "
                        f"id IN ({', '.join('?' for _ in part)})",
                        tuple(part)):
            now[r["id"]] = dict(r)
    files = []
    for g in out["files"]:
        g["forms"] = _ruled_neighbours(
            [_apply_ruling(f, ruling_of(now[f["id"]]))
             for f in g["forms"]
             if now.get(f["id"], {}).get("state") == "written"])
        g["count"] = len(g["forms"])
        g["undecided"] = sum(1 for f in g["forms"]
                             if f["found"] and not f["ruling"])
        g["invalid"] = sum(1 for f in g["forms"] if not f["found"])
        if g["forms"] or g.get("state") == "conflict":
            files.append(g)
    out["files"] = files
    out["total"] = sum(g["count"] for g in files)
    return out


def refresh_cache(key: tuple, db: Database, manuscript: dict, read) -> None:
    """Read the listing again (`read(db)`) into the cache; an error is
    kept beside the last good listing, never over it."""
    e = _entry(key)
    with _CLOCK:
        e["refreshing"] = True
    try:
        _store(key, read(db), db, manuscript)
    except Exception as err:  # noqa: BLE001 — shown on the page
        with _CLOCK:
            e["error"] = f"{type(err).__name__}: {err}"
            e["mono"] = time.monotonic()
    finally:
        with _CLOCK:
            e["refreshing"] = False


def kick(key: tuple) -> None:
    """Ask the background thread (if running) to read the Doc now."""
    with _CLOCK:
        e = _CACHE.get(key)
    if e is not None:
        e["kick"].set()


def _watch(key: tuple, manuscript: dict, read, open_db) -> None:
    e = _entry(key)
    db = open_db()
    while True:
        kicked = e["kick"].wait(WATCH_EVERY)
        with _CLOCK:
            if kicked:
                # Say a read is under way before the kick is cleared, so
                # the page never sees neither.
                e["refreshing"] = True
            e["kick"].clear()
        try:
            due = (kicked or e["data"] is None
                   or time.monotonic() - e["mono"] >= REFRESH_EVERY
                   or _fingerprint(db, manuscript) != e["fp"])
        except Exception:  # noqa: BLE001 — try again on the next tick
            due = False
        if due:
            refresh_cache(key, db, manuscript, read)


def start_watch(key: tuple, manuscript: dict, read, open_db) -> None:
    """Start the manuscript's background reader once (a daemon thread with
    its own database connection)."""
    e = _entry(key)
    with _CLOCK:
        if e["thread"] is not None:
            return
        e["thread"] = threading.Thread(
            target=_watch, args=(key, manuscript, read, open_db),
            daemon=True, name=f"forms-cache-{key[1]}")
        e["thread"].start()


def cached_listing(key: tuple, db: Database, manuscript: dict, read, *,
                   refresh: bool = False, now: bool = False,
                   watch: bool = True, open_db=None) -> dict:
    """The page's read: the cached listing with rulings laid over it,
    `cached_at` and `age` (seconds), and `refreshing`. With no cache yet
    it reads at once. `refresh` asks the background thread to read
    again; `now` reads at once (after a conflict choice, which the
    cache does not lay over). `watch` starts that thread when it is not running."""
    e = _entry(key)
    if watch:
        start_watch(key, manuscript, read,
                    open_db or (lambda: api.open_db(key[0])))
    if now or e["data"] is None:
        refresh_cache(key, db, manuscript, read)
        if e["data"] is None:
            raise ValueError(e["error"] or "the forms could not be read")
    elif refresh:
        e["kick"].set()
    with _CLOCK:
        data, at, mono = e["data"], e["at"], e["mono"]
        refreshing = e["refreshing"] or e["kick"].is_set()
        error = e["error"]
    out = _overlay(db, manuscript, data)
    out.update(cached_at=at, age=round(time.monotonic() - mono, 1),
               refreshing=refreshing, refresh_error=error)
    return out


def warm(workspace: str | None, name: str | None) -> None:
    """Start the background reader for the server's manuscript when the
    server starts, so the forms are ready before the page is opened."""
    from . import audiobook

    session = audiobook.session(workspace, name)
    m = session.manuscript
    start_watch((workspace, m["name"]), m,
                lambda tdb: _read_listing(session, tdb, m),
                lambda: api.open_db(workspace))


def warm_all(workspace: str | None) -> list[str]:
    """Start the background reader for every manuscript with forms open
    in its Doc (a `written` thread), not only the server's own, so whichever
    manuscript the author opens on the page is already read. Returns the
    names started."""
    db = api.open_db(workspace)
    try:
        names = [r["name"] for r in db.all(
            "SELECT DISTINCT m.name FROM manuscripts m "
            "JOIN doc_threads t ON t.manuscript_id = m.id "
            "WHERE t.state = 'written' ORDER BY m.name")]
    finally:
        try:
            db.close()
        except Exception:  # noqa: BLE001
            pass
    started = []
    for name in names:
        try:
            warm(workspace, name)
            started.append(name)
        except Exception as err:  # noqa: BLE001 — that one reads on demand
            print(f"  merge forms: background reading for {name} not started ({err})")
    return started


# ------------------------------------------------------------ strip editor
#
# The strip editor (`comic_page`, `/api/comic`) shows a comic strip's forms on
# its balloons and rules on them there: the same threads, the same held
# rulings (`decide`) and the same merge as this page, for one strip.

STRIP_METHODS = ("stripForms", "ruleForm", "mergeStrip")


def _strip_rel(manuscript: dict, stem: str) -> str:
    if not re.fullmatch(r"[\w.-]+", stem or ""):
        raise ValueError("a strip is named by its file stem")
    rel = f"{stem}.md"
    if not (Path(manuscript["path"]) / rel).exists():
        raise LookupError(f"no strip '{stem}'")
    return rel


def _strip_form(thread: dict, form: dict | None) -> dict:
    """One form as the strip editor marks it on its balloon: its line (panel
    key, n, speaker), the words now and the proposal's words as the tab
    holds them (an edit made in the Doc shows), and the held ruling. A
    ruling made on words the tab no longer reads counts as none, as on the
    Merge forms page."""
    where = _meta(thread).get("strip") or {}
    current = form["new"] if form is not None else None
    ruling = ruling_of(thread)
    if ruling and current is not None and current != ruling.get("seen"):
        ruling = None
    return {"id": thread["id"], "panel": where.get("panel"),
            "n": int(where.get("n") or 0), "speaker": where.get("speaker") or "",
            "old": thread.get("proposed_old") or "",
            "new": current if current is not None else thread.get("proposed_new") or "",
            "origin": thread.get("origin") or "",
            "ruling": ({"verdict": ruling["verdict"], "text": ruling.get("text")}
                       if ruling else None)}


def _strip_read(db: Database, manuscript: dict, rel: str, services):
    """(header, threads, pairs) for one strip: the links, its open line
    forms, and each one's form in the tab as it stands (one read of the tab,
    only when there are forms and a tab)."""
    links = gdocs.doc_status(db, manuscript)
    master = links.get("_master_id")
    entry = links.get(rel) if isinstance(links.get(rel), dict) else {}
    tab = entry.get("tab_id")
    header = {"docUrl": gdocs.tab_url(master) if master else None,
              "tabUrl": gdocs.tab_url(master, tab) if master and tab else None,
              # The Merge forms page on this tab (App.tsx's #<manuscript>/forms:<file>).
              "formsUrl": f"#{manuscript['name']}/forms:{rel}"}
    threads = [t for t in open_threads(db, manuscript, rel).get(rel, [])
               if _meta(t).get("strip")]
    if not (master and tab and threads):
        return header, threads, {}
    service, docs_service = services()
    view = gdocs.doc_three_way(db, manuscript, rel, service, docs_service)
    pairs = api.pair_external_forms(
        view["tab"], threads,
        api.foreign_records(db, manuscript["id"], rel, threads))
    return header, threads, pairs


def strip_forms(db: Database, manuscript: dict, stem: str, services) -> dict:
    """`stripForms`: {docUrl, tabUrl, formsUrl, forms}. Read-only; with no
    Doc, no forms and null links. `services` returns the (Drive, Docs) pair
    and is called only when the tab must be read."""
    rel = _strip_rel(manuscript, stem)
    header, threads, pairs = _strip_read(db, manuscript, rel, services)
    if not pairs:
        return {**header, "forms": []}
    threads = sorted(threads, key=lambda t: (t["id"] not in pairs,
                                             pairs.get(t["id"], {}).get("start", 0)))
    return {**header, "forms": [_strip_form(t, pairs.get(t["id"]))
                                for t in threads]}


def rule_strip_form(db: Database, manuscript: dict, stem: str, thread_id: str,
                    verdict: str | None, text: str | None, services) -> dict:
    """`ruleForm`: hold a ruling on one of the strip's forms exactly as the
    Merge forms page does (`decide`, `metadata.page_ruling`); verdict None
    takes it back. Returns the form as `stripForms` gives it."""
    rel = _strip_rel(manuscript, stem)
    header, threads, pairs = _strip_read(db, manuscript, rel, services)
    mine = next((t for t in threads if t["id"] == thread_id), None)
    if mine is None:
        raise LookupError(f"no open form {thread_id} on strip '{stem}'")
    form = pairs.get(thread_id)
    decide(db, manuscript, thread_id, "clear" if verdict is None else str(verdict),
           form["new"] if form is not None else None, text)
    fresh = next(t for t in open_threads(db, manuscript, rel).get(rel, [])
                 if t["id"] == thread_id)
    return _strip_form(fresh, form)


def merge_strip(db: Database, manuscript: dict, stem: str, service,
                docs_service, config: dict | None = None) -> dict:
    """`mergeStrip`: this page's merge, for the strip's one file."""
    return merge(db, manuscript, _strip_rel(manuscript, stem), service,
                 docs_service, config)


def strip_method(method: str, params: dict[str, Any], workspace: str | None,
                 db: Database, manuscript: dict) -> dict:
    """The strip editor's three form methods, for `comic_page.dispatch`. The
    Google services are the audio page session's, as for this page."""
    from . import audiobook

    def services():
        _config, service, docs_service = audiobook.session(
            workspace, manuscript["name"])._doc_services()
        return service, docs_service

    stem = str(params.get("stem") or "")
    if method == "stripForms":
        return strip_forms(db, manuscript, stem, services)
    if method == "ruleForm":
        verdict = params.get("verdict")
        return rule_strip_form(db, manuscript, stem, str(params["id"]),
                               None if verdict is None else str(verdict),
                               params.get("text"), services)
    if method == "mergeStrip":
        config, service, docs_service = audiobook.session(
            workspace, manuscript["name"])._doc_services()
        try:
            return merge_strip(db, manuscript, stem, service, docs_service, config)
        finally:
            kick((workspace, manuscript["name"]))
    raise ValueError(f"unknown method '{method}'")


def dispatch(method: str, params: dict[str, Any],
             workspace: str | None = None) -> dict:
    """The page's API (`/api/forms`): list, decide, merge (at once),
    enqueue (merge on the queue's thread; with `conflict: true` and the
    `key` the page showed, land the file's settled conflict instead),
    queue (its state), settle (hold a choice on one conflict card) and
    land (a conflict landing at once). Every method
    names the manuscript. The database and the Google services are the
    audio page's session's, as for the Dev edit."""
    from . import audiobook

    session = audiobook.session(workspace, params.get("manuscript"))
    manuscript = session.manuscript
    db = session._thread_db()
    try:
        if method == "list":
            if params.get("cached"):
                # The page: the cached listing at once, its age, and (with
                # `refresh`) a background re-read it polls for.
                return cached_listing(
                    (workspace, manuscript["name"]), db, manuscript,
                    lambda tdb: _read_listing(session, tdb, manuscript),
                    refresh=bool(params.get("refresh")),
                    now=bool(params.get("now")))
            return _store((workspace, manuscript["name"]),
                          _read_listing(session, db, manuscript), db,
                          manuscript)
        if method == "summary":
            return summary(db, manuscript)
        if method == "decide":
            return decide(db, manuscript, str(params["id"]),
                          str(params["verdict"]), params.get("seen"),
                          params.get("text"), params.get("prefix"),
                          params.get("suffix"))
        if method == "accept_all":
            return accept_all(db, manuscript, str(params["file"]),
                              params.get("forms") or [])
        if method == "merge":
            config, service, docs_service = session._doc_services()
            try:
                return merge(db, manuscript, str(params["file"]), service,
                             docs_service, config)
            finally:
                kick((workspace, manuscript["name"]))
        if method == "settle":
            return settle(db, manuscript, str(params["file"]),
                          str(params["region"]), str(params["verdict"]),
                          params.get("text"))
        if method == "land":
            config, service, docs_service = session._doc_services()
            try:
                return land_conflict(db, manuscript, str(params["file"]),
                                     params.get("key"), service,
                                     docs_service, config)
            finally:
                kick((workspace, manuscript["name"]))
        key = (workspace, manuscript["name"])
        if method == "enqueue":
            return enqueue(key, str(params["file"]),
                           merge_call(session, bool(params.get("conflict")),
                                      params.get("key")))
        if method == "queue":
            return queue_status(key)
    except (LookupError, ValueError, KeyError) as err:
        return {"error": str(err)}
    return {"error": f"unknown method '{method}'"}
