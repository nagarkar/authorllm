"""The finding→edit door, and its LOCAL settle transport
(docs/filter-pass-design.md §2).

The contract, stated once:

    A producer may stage an edit if it supplies a `file` in the
    manuscript's reading order, a 1-based unit index `n` into
    `passes.paragraphs_of(<that file's text>)`, the unit's `echo`, a
    non-empty `new` free of the reserved markers, and a `why`. The
    HARNESS supplies `old` from the file itself; the producer never
    supplies it. In return the edit receives a `doc_threads` row whose
    shape it does not own, the triage verbs with their evidence, the
    compose-and-pause, the resolve with the author's post-edits winning,
    the proposal→final diff as evidence, and the rollback to a pinned
    version. A producer that cannot supply a verbatim-anchored unit gets
    NOTHING — no partial admission, no fuzzy match, no closest
    paragraph.

`origin_type` names the producer: `author_comment`, `critique`,
`filter`, and `lens` when a lens finding starts carrying a proposal.

This module owns only the parts that are genuinely new — staging from a
source-derived `old`, the local transport (mark / read back / unmark),
the direct apply, and the rollback. It CALLS `passes` and `threads`; it
moves nothing out of either, so the critique pass's behaviour is byte
for byte what it was.
"""

from __future__ import annotations

import json
from pathlib import Path

from .db import Database, ko_fields
from . import passes
from . import form_grammar


def is_marked(text: str) -> bool:
    """True when the raw bytes carry a `<<old>>{{new}}` form.

    A BYTE check on the file, exactly as `revisions.is_placeholder` is, and
    deliberately not a database query: it is the guard that survives a
    database that has lost the run row, and the state it describes is
    fully described by the bytes.

    The REPLACE form only. `form_grammar.pending_forms` also reports a bare
    `{{…}}` as an insertion, which is right for a Doc tab and wrong for
    a manuscript file — an essay containing `{{title}}` is not
    mid-settle, and treating it as such refused its Doc push forever
    with a message about a resolve that does not exist. A filter never
    stages an insertion, so nothing this predicate guards is missed."""
    return form_grammar.has_replacement(text)


# --------------------------------------------------------- staging

def stage_edits(db: Database, manuscript_id: str, owner_id: str, file: str,
                source_text: str, entries: list[dict],
                origin_type: str = "filter",
                verb_stem: str = "filter") -> list[dict]:
    """Stage validated entries as `doc_threads` rows.

    `entries` carry `n`, `new`, `why` and an optional `ref`; **`old` is
    read HERE, from `source_text`**, and never from the producer. This
    is the strongest form of the anchoring law available and it is the
    same rule the critique design states: pending-form writes cannot
    drift, because the text they claim to replace is the text that is
    actually there.

    `origin_id` is `{owner}:{file}:{ordinal}` — the shape `passes.stage`
    already builds — so a re-run over the same units REPLACES in place
    under the existing UNIQUE (manuscript_id, origin_type, origin_id)
    constraint rather than colliding with it. Entries are ordered by
    unit, so the ordinal is stable across re-runs of the same window.
    """
    from . import structure
    ms = db.one("SELECT path FROM manuscripts WHERE id = ?", (manuscript_id,))
    if ms and ms["path"]:
        structure.decline_owner_edits(ms["path"], file, f"{verb_stem} staging")
    # A comic strip's units are its live lines' words, hidden panels left
    # out (`passes.file_units`); each form records its line.
    strip = bool(ms and ms["path"]
                 and passes.strip_hidden(ms["path"], file, source_text) is not None)
    lines = passes.strip_lines(ms["path"], file, source_text) if strip else []
    units = ([line["words"] for line in lines] if strip
             else passes.paragraphs_of(source_text))
    prefix = f"{owner_id}:{file}:"
    existing = {
        r["origin_id"]: dict(r) for r in db.all(
            "SELECT * FROM doc_threads WHERE manuscript_id = ? AND "
            "origin_type = ? AND file = ? AND origin_id LIKE ?",
            (manuscript_id, origin_type, file, prefix + "%"))}
    from . import comic
    for entry in entries:
        if not 1 <= entry["n"] <= len(units):
            raise ValueError(f"{file}: unit {entry['n']} is out of range (the "
                             f"file has {len(units)}). Nothing was staged.")
        if strip and "\n" in entry["new"]:
            raise ValueError(
                f"{file}: unit {entry['n']} is a line of the comic strip and "
                f"its new words span lines; a balloon's words stay on one "
                f"line. Nothing was staged.")
        if strip and comic.has_tag(entry["new"]):
            raise ValueError(
                f"{file}: unit {entry['n']} is a line of the comic strip and "
                f"its new words carry a tag ([Footnote: …], [Judgment: …] and "
                f"the like); a balloon holds only words. Nothing was staged.")
    staged: list[dict] = []
    used: set[str] = set()
    for ordinal, entry in enumerate(sorted(entries, key=lambda e: e["n"]), 1):
        n = entry["n"]
        old = units[n - 1]
        origin_id = f"{prefix}{ordinal}"
        meta = {"kind": "replace", "anchor_paragraph": n,
                "intent_id": None, "original_new": entry["new"],
                "ref": entry.get("ref") or None, "unit": n}
        if strip:
            meta["strip"] = comic.line_identity(lines[n - 1])
        fields = {
            "proposed_old": old, "proposed_new": entry["new"],
            "note": entry.get("why") or "", "state": "proposed",
            "our_reply_ids": "[]", "last_author_reply_id": None,
            "scope_kind": "file", "scope_ref": file,
            "metadata": json.dumps(meta),
        }
        if origin_id in existing:
            prior = existing[origin_id]
            if prior["state"] == "written":
                # A written row is a form the author is reading in the
                # file RIGHT NOW. Resetting it to 'proposed' would
                # un-pend it silently and lift the push guard on a file
                # whose bytes still carry the markers — the same rule
                # `passes.stage` states for the Doc pause.
                unmark = (f" or put the text back ('{verb_stem} unmark "
                          f"{file}')" if verb_stem == "filter" else "")
                raise ValueError(
                    f"{file}: a staged edit at unit {n} is already "
                    f"written into the file — settle it "
                    f"('{verb_stem} settle {file}'){unmark} before "
                    f"re-staging.")
            db.update("doc_threads", prior["id"], fields)
            row = {**prior, **fields}
        else:
            row = ko_fields("dt")
            row.update(manuscript_id=manuscript_id, origin_type=origin_type,
                       origin_id=origin_id, file=file, anchor_quote=None,
                       **fields)
            db.insert("doc_threads", row)
        staged.append(row)
        used.add(origin_id)
    # SUPERSEDE. A re-record of the same window is the authoritative
    # answer for it, so an ordinal the new reply did not reach is a
    # proposal that no longer exists — the model changed its mind about
    # unit 4 and now leaves it alone. Without this the stale row survived
    # as `proposed`, showed up in the next `filter edits` list under a
    # number the author would read as current, and could be accepted into
    # a resolve it was never part of.
    #
    # `passes.stage` does exactly this for the critique pass and for the
    # same reason; the door's two producers now agree about it.
    #
    # Written rows are NOT withdrawn: those are forms the author is
    # reading in the file right now, and the re-stage above has already
    # refused rather than reaching one.
    for origin_id, prior in existing.items():
        if origin_id not in used and prior["state"] in ("proposed",
                                                        "accepted",
                                                        "rejected"):
            db.update("doc_threads", prior["id"], {"state": "withdrawn"})
    return staged


def door_threads(db: Database, manuscript_id: str, file: str,
                 states=("proposed", "accepted", "rejected"),
                 origin_type: str = "filter") -> list[dict]:
    """This producer's staged edits, in staging order."""
    return passes.staged_threads(db, manuscript_id, file, states=states,
                                 origin_type=origin_type)


def withdraw(db: Database, manuscript_id: str, file: str,
             origin_type: str = "filter") -> int:
    """Withdraw every open staged edit of this producer on this file.
    Written rows are NOT touched: they are the pause, and unmark is the
    verb that ends it."""
    rows = door_threads(db, manuscript_id, file, origin_type=origin_type)
    for row in rows:
        db.update("doc_threads", row["id"], {"state": "withdrawn"})
    return len(rows)


# ------------------------------------------------- the local transport

def apply_accepted(text: str, threads: list[dict]) -> str:
    """The essay with every thread in `threads` applied directly.

    Exactly the composition `compose_marked_text` performs — including
    its drift check, which raises rather than applying to a moved target
    — with the forms then collapsed to their NEW halves. Callers pass
    the accepted set. Written this way on purpose: a second composition
    routine is a second way for the door to be wrong about where an
    edit goes."""
    return form_grammar.approved_text(passes.compose_marked_text(text, threads))


def mark_local(path: Path, text: str, threads: list[dict]) -> str:
    """Compose the marked text and write it to the LOCAL file — the
    filter's pause. Visible `<<old>>{{new}}` in the file is the
    affordance, because the author reads these files in Obsidian and a
    hidden marker fails in exactly the place that matters (§14.3's
    argument for the placeholder, applied again).

    Returns the marked text. The read-back assertion is the caller's:
    it owns the refusal wording and the unmark."""
    marked = passes.compose_marked_text(text, threads)
    path.write_text(marked, encoding="utf-8")
    return marked


def unmark(path: Path) -> tuple[str, list[str]]:
    """Put the ORIGINAL text back: every `<<old>>{{new}}` form collapses
    to its old half. `strip_replacements` warns rather than guessing on
    stray or unbalanced markers, and those warnings are returned rather
    than swallowed — a two-line recovery for a state that is fully
    described by the bytes.

    The narrow strip, for the reason `is_marked` gives: an unmark that
    also deleted the author's `{{title}}` would be a recovery that
    damaged the file it recovered."""
    text, warnings = form_grammar.strip_replacements(path.read_text(encoding="utf-8"))
    path.write_text(text, encoding="utf-8")
    return text, warnings


def resolve_local(db: Database, manuscript_id: str, file: str, path: Path,
                  origin_type: str = "filter",
                  evidence_type: str = "filter_edit"
                  ) -> tuple[str, list[dict], list[dict]]:
    """Read the marked local file back and finalize it.

    Byte for byte the critique resolve's second half, with
    `gdocs.tab_marked_markdown` replaced by `path.read_text`:
    `form_grammar.pending_forms` → `passes.final_text_from_marked` →
    `passes.record_resolution`, all three unchanged. The author's
    post-edits to the `{{new}}` halves win, as always.

    Returns `(final_text, forms, diffs)`. It does NOT write the file:
    the caller snapshots first (an uncollected local edit must never be
    lost to this write) and owns the normalization."""
    written = door_threads(db, manuscript_id, file, states=("written",),
                           origin_type=origin_type)
    if not written:
        raise LookupError(
            f"nothing is written into {file} — there is no pause to "
            "finalize.")
    marked = path.read_text(encoding="utf-8")
    # REPLACE forms only, for the third time and for the same reason: an
    # unmatched insertion form collapses to its old half, which for an
    # insertion is the empty string — so a resolve that looked at bare
    # `{{…}}` would DELETE the author's `{{title}}` from the finished
    # essay. The critique pass keeps both kinds, where both are its own.
    final, forms = passes.final_text_from_marked(marked, written=written,
                                                 kinds=("replace",))
    diffs = passes.record_resolution(db, manuscript_id, file, forms,
                                     origin_type=origin_type,
                                     evidence_type=evidence_type,
                                     final_text=final)
    return final, forms, diffs


def rollback(db: Database, manuscript: dict, file: str,
             version_id: str) -> str:
    """Restore the file from a pinned version (revisions.py).

    The verdicts stay: they are evidence, and evidence is not undone by
    putting text back. Raises rather than guessing when the pinned
    version does not carry this file."""
    from . import revisions

    if revisions.version_by_id(db, version_id) is None:
        raise LookupError(f"no pinned version {version_id}")
    text = revisions.file_at(db, version_id, file)
    if text is None:
        raise LookupError(
            f"the pinned version does not carry {file} — refusing to "
            "guess what its text was.")
    (Path(manuscript["path"]) / file).write_text(text, encoding="utf-8")
    return text
