"""What an engine is given for a turn: the standing blocks, the essay as it
stands, and the turns so far (design §11.3, §11.9 Q5, Q13, Q15).

Each other essay goes in at most once: whole and labelled with its roles
(`essays` block) when it is on the reference or voice list, as a summary
(`aware` block) when it is only on the aware list (`ESSAY_LABEL_LEGEND`
says why).

The standing blocks come first and in a fixed order, so an engine can keep
them in its prompt cache; only the essay and the turns change from turn to
turn. The record is the continuity: any engine rebuilds its whole context
from it, which is what makes an engine switch mid-instance safe (Q7).

Library files (build plan §12 row 3 writes them; a missing file gives an
empty block marked `missing`, so the shape never changes):

    library/workflow/charter.md          the partner charter (Q15)
    library/workflow/roles/<step>.md     the role lines for a step
    library/workflow/briefs/<step>.md    the step's brief (letter, construction, ...)
    library/workflow/filters/<name>.md   one filter's text
    library/workflow/order.toml          `order = [...]`: the standard filter order
    library/workflow/protected-register.md  sent when the essay's toc entry
                                         says `register = "protected"`

`AUTHORLM_WORKFLOW_LIBRARY` points elsewhere (tests).
"""

from __future__ import annotations

import os
import tomllib
from pathlib import Path

from .. import structure, styles
from ..db import Database
from . import core

LIBRARY_ENV = "AUTHORLM_WORKFLOW_LIBRARY"
# The order of the standing blocks. Never reorder casually: a change here
# invalidates every engine's cached prefix.
BLOCK_ORDER = ("charter", "role", "brief", "author-brief", "filters",
               "style-rules", "author-decisions", "protected-register", "essays",
               "aware", "sources", "letter-in-force")
# `sources` (core.LISTS): drafts the author named for this workflow, sent
# whole. They are not part of the book: material to draw on, never essays
# to change or to cite as the book.
SOURCES_LEGEND = (
    "Source material the author gave this workflow: drafts outside the "
    "book (an outline, passages set aside, notes), each sent whole. Draw "
    "on them as the brief says. They are not part of the book: never cite "
    "them as the book, and never propose changes to them.")
# Owner, 2026-11-26: "if an essay is in more than one list, reference and
# voice, we should be sending the essay and then saying whether this essay
# should apply to reference or reference and voice, or just voice." So an
# essay on the reference or voice list (or both) is sent whole once, in
# the `essays` block, labelled with its roles; an aware essay already sent
# whole gets no summary (its label says "also aware"). This line opens the
# block so the model can read the labels; the briefs use the same words.
ESSAY_LABEL_LEGEND = (
    "Other essays of the book, each sent once and whole, labelled with the "
    "roles the author gave it: [reference] its content binds (claims, "
    "facts, terms, what it already says) and its style is never imitated; "
    "[voice] a model of the author's style only, its content does not bind; "
    "[reference and voice] both. \"also aware\" means it is on the aware "
    "list too (keep it in mind); it is not sent again as a summary. "
    "\"may be changed\" means the author listed it as an essay this "
    "workflow may also change: propose its changes only in the wrap-up's "
    "`elsewhere` items, never in this essay's forms.")
# Owner, 2026-11-26: `register = "protected"` is a generic toc attribute and
# every workflow honours it strongly. Driven by the flag only, never by a
# file name. Used when the library file is not there.
PROTECTED_REGISTER_FALLBACK = (
    "This text's register is protected: do not change its diction, cadence "
    "or voice; propose only changes of meaning, structure or fact.")
REGISTER_KEY, PROTECTED = "register", "protected"
# Which brief and role a step reads. Wrap-up is part of construction (Q23);
# lint has no model work of its own beyond the filters' roles.
STEP_BRIEF = {"start": "start", "letter": "letter",
              "construction": "construction", "wrapup": "construction",
              "filters": "filters", "lint": "filters", "done": "filters"}


def library_dir() -> Path:
    override = os.environ.get(LIBRARY_ENV, "")
    if override:
        return Path(override)
    return Path(__file__).resolve().parents[2] / "library" / "workflow"


def _read(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return None


def standard_order() -> list[str]:
    """The standard order of every filter (Q12), or [] when the library has
    not written it yet."""
    text = _read(library_dir() / "order.toml")
    if not text:
        return []
    try:
        order = tomllib.loads(text).get("order") or []
    except tomllib.TOMLDecodeError:
        return []
    return [o for o in order if isinstance(o, str)]


# The manuscript's own filters (`authorlm filter`: its `_filters/` and the
# shared filter library it sees) are on the filter step too: the author
# knows the manuscript, so its filters are offered with the standard
# passes (owner: "We know what the manuscript is, so we should be able to
# get that list and put it in there"). They start unticked and run after
# the passes on what a sentence claims and before the line and copy
# passes, so the sentence-level passes tidy what they change. A name that
# is also a standard pass is the standard pass.
MANUSCRIPT_FILTERS_BEFORE = "plain-reader"


def manuscript_filters(manuscript: dict | None) -> list[dict]:
    """The manuscript's own filters as {name, summary, source}, without
    the standard passes' names and without a malformed one."""
    if not manuscript:
        return []
    from .. import filters
    std = set(standard_order())
    try:
        listed = filters.list_filters(manuscript)
    except OSError:
        return []
    return [{"name": f["name"], "summary": f["summary"], "source": f["source"]}
            for f in listed if not f.get("error") and f["name"] not in std]


def filter_order(manuscript: dict | None = None) -> list[str]:
    """`standard_order()` with the manuscript's own filters in their place
    (before `MANUSCRIPT_FILTERS_BEFORE`, else at the end)."""
    order = standard_order()
    own = [f["name"] for f in manuscript_filters(manuscript)]
    at = (order.index(MANUSCRIPT_FILTERS_BEFORE)
          if MANUSCRIPT_FILTERS_BEFORE in order else len(order))
    return order[:at] + own + order[at:]


def filter_text(manuscript: dict | None, name: str) -> str | None:
    """A chosen filter's text: the workflow library's pass, else the
    manuscript's own filter (its prompt, front matter left off)."""
    text = _read(library_dir() / "filters" / f"{name}.md")
    if text is not None or not manuscript:
        return text
    from .. import filters
    try:
        meta, body = filters.load_filter(manuscript, name)
    except (LookupError, ValueError, OSError):
        return None
    if meta.get("prelude"):
        # Outside a workflow a prelude turn writes this filter's registry
        # first; here the whole essay is in the session, so the engine
        # draws the registry from it once and keeps to it for every unit.
        body = ("(In this workflow no separate prelude runs: where this "
                "filter refers to its prelude or registry, draw that registry "
                "from the whole essay in this session before the first unit, "
                "and hold every unit to the same one.)\n\n" + body)
    return body


def _block(name: str, text: str | None, **extra) -> dict:
    return {"name": name, "text": text or "", "missing": text is None, **extra}


def _essay_text(files: dict, name: str) -> str | None:
    return files.get(name)


def is_protected(files: dict, file: str) -> bool:
    """Whether the essay's toc entry says `register = "protected"`."""
    attrs = structure.toc_attrs(files.get(structure.TOC_FILENAME) or "")
    return attrs.get(file, {}).get(REGISTER_KEY) == PROTECTED


def standing_context(db: Database, manuscript: dict, instance: dict,
                     files: dict | None = None) -> list[dict]:
    """The standing blocks of the instance's session, in `BLOCK_ORDER`.
    Lists go in reading order, whatever order the author added them in, so
    the same lists always give the same bytes. Read-only."""
    files = core._files(manuscript) if files is None else files
    order = core.reading_order(manuscript, files)
    lib = library_dir()
    step = STEP_BRIEF[instance["step"]]
    blocks = [
        _block("charter", _read(lib / "charter.md")),
        _block("role", _read(lib / "roles" / f"{step}.md"), step=step),
        _block("brief", _read(lib / "briefs" / f"{step}.md"), step=step),
        _block("author-brief", instance["brief"]),
    ]
    # Q13: the chosen filters' text goes in once, at the filter step; each
    # unit's turn then names the filters to apply.
    if instance["step"] in core.FILTER_PHASE and instance["filters"]:
        parts, missing = [], []
        for name in instance["filters"]:
            text = filter_text(manuscript, name)
            if text is None:
                missing.append(name)
            else:
                parts.append(f"## {name}\n\n{text}")
        blocks.append(_block("filters", "\n\n".join(parts),
                             names=list(instance["filters"]),
                             missing_filters=missing))
    else:
        blocks.append(_block("filters", ""))
    blocks.append(_block("style-rules",
                         styles.render(db, manuscript["id"], instance["file"])))
    # The filters' session is fresh (`instance_context`): what the author
    # decided at construction and the wrap-up reaches it as his recorded
    # principles and rulings, not as that conversation. Empty before the
    # filters, so the earlier steps' standing part (and cache) is unchanged.
    blocks.append(_block("author-decisions",
                         principles_text(db, instance)
                         if instance["step"] in core.FILTER_PHASE else ""))
    if is_protected(files, instance["file"]):
        text = _read(lib / "protected-register.md") or PROTECTED_REGISTER_FALLBACK
        blocks.append(_block("protected-register", text, protected=True))
    else:
        blocks.append(_block("protected-register", "", protected=False))

    def ordered(names):
        # Name breaks ties (files gone from the toc), so a set in gives
        # the same bytes out every time.
        return sorted(names, key=lambda n: (order.index(n) if n in order
                                            else len(order), n))

    whole = ordered(set(instance["reference"]) | set(instance["voice"])
                    | set(instance.get("edit") or []))
    roles = {name: [r for r in core.LISTS if name in (instance.get(r) or [])]
             for name in whole}
    parts = []
    for name in whole:
        text = _essay_text(files, name)
        parts.append(f"=== {name} [{essay_label(roles[name])}] ===\n\n"
                     + (text if text is not None else "(missing on disk)"))
    blocks.append(_block("essays", (ESSAY_LABEL_LEGEND + "\n\n" + "\n\n".join(parts))
                         if parts else "", essays=whole, roles=roles))
    summaries = {r["file"]: r["summary"] for r in db.all(
        "SELECT file, summary FROM essay_summaries WHERE manuscript_id = ? "
        "AND status = 'current'", (manuscript["id"],))}
    parts, no_summary = [], []
    aware = ordered(instance["aware"])
    for name in aware:
        if name in roles:
            continue  # sent whole above; its label says it is also aware
        if name in summaries:
            parts.append(f"=== {name} ===\n\n{summaries[name]}")
        else:
            no_summary.append(name)
    blocks.append(_block("aware", "\n\n".join(parts), essays=aware,
                         sent_whole=[n for n in aware if n in roles],
                         no_summary=no_summary))
    sources = list(instance.get("sources") or [])
    parts = []
    for name in sources:
        text = core.source_text(manuscript, name)
        parts.append(f"=== {name} [source, not part of the book] ===\n\n"
                     + (text if text is not None else "(missing on disk)"))
    blocks.append(_block("sources", (SOURCES_LEGEND + "\n\n" + "\n\n".join(parts))
                         if parts else "", files=sources))
    blocks.append(_block("letter-in-force",
                         "" if instance["step"] in core.FILTER_PHASE
                         else letter_in_force(db, instance)))
    assert tuple(b["name"] for b in blocks) == BLOCK_ORDER
    return blocks


def principles_text(db: Database, instance: dict) -> str:
    """The principles and rulings the author recorded on the instance
    (`workflow_decisions`, kinds principle and ruling), his words each, in
    the order he gave them; "" when there are none."""
    rows = [d for d in core.decisions(db, instance)
            if d["kind"] in ("principle", "ruling")]
    lines = []
    for d in rows:
        scope = (d["reason"] or "").partition("scope: ")[2].strip()
        lines.append(f"- {d['kind']}: {d['words']}"
                     + (f" (scope: {scope})" if scope else ""))
    out = []
    if lines:
        out.append("What the author decided earlier in this workflow, in his "
                   "words. A ruling binds; a principle is his stated practice, "
                   "weighed with judgment as rule 3 of the brief says. Neither "
                   "is a style law until he promotes it.\n\n" + "\n".join(lines))
    words = earlier_words(db, instance)
    if words:
        out.append(words)
    return "\n\n".join(out)


# The live comparison of 2026-11-28 (three sections of the owner's essay,
# old session and fresh): with only the principles, the fresh session put
# back a passage the author had turned down at construction; the long
# session knew it. So the author's own words before the filters (his redo
# notes and discussion messages, a few thousand tokens, not the model's
# replies) and the wrap-up passages he declined go in with them.

def earlier_words(db: Database, instance: dict) -> str:
    """The author's redo notes and discussion messages from the steps
    before the filters, in order, and the wrap-up items he rejected; ""
    when there are none."""
    turns = [t for t in core.turns(db, instance)
             if t["step"] not in core.FILTER_PHASE]
    said = []
    for t in turns:
        if t["action"] not in ("redo", "discuss") or t["step"] == "letter":
            continue
        text = (t["author_text"] or "").strip()
        blurbs = ", ".join(t.get("blurbs") or [])
        if text or blurbs:
            said.append(f"- [{t['action']} {t['unit_label']}] "
                        + text + (f" (ticked: {blurbs})" if blurbs else ""))
    declined = []
    from .. import workflow_page  # the wrap-up's items; imported late (cycle)
    for it in workflow_page._wrapup(turns)["items"]:
        if it["state"] in ("rejected", "dropped"):
            prop = ((it.get("form") or {}).get("proposed") or "").strip()
            declined.append(f"- {it['kind']}: {it['before'].strip()}"
                            + (f"\n  (proposed: {prop})" if prop else ""))
    parts = []
    if said:
        parts.append("The author's own words at construction and the wrap-up "
                     "(his notes on redos and his side of discussions; the "
                     "essay already holds what he accepted):\n\n" + "\n".join(said))
    if declined:
        parts.append("Wrap-up items the author declined; do not put them back:"
                     "\n\n" + "\n".join(declined))
    return "\n\n".join(parts)


def essay_label(roles: list[str]) -> str:
    """The label an essay sent whole carries: the roles it plays, from
    the instance's lists, in one fixed wording (ESSAY_LABEL_LEGEND explains it)."""
    binding = [r for r in ("reference", "voice") if r in roles]
    label = " and ".join(binding)
    if "aware" in roles:
        label += ", also aware"
    if "edit" in roles:
        label += (", " if label else "") + "may be changed"
    return label


# The letter in force (core.py, "the letter in force"). While the instance
# has one letter the block is empty, and an engine leaves an empty block out
# of its standing part, so nothing changes for it. Once a letter replaces
# another (a revision, or a redraft at the letter step), the block names the
# letter in force: the standing part changes, so the engine's next turn
# rebuilds its session from the record (engines/base.py), once, and every
# earlier letter in that session is marked as history (`_history`). Last in
# BLOCK_ORDER, so the cached prefix before it is untouched.

def letter_turns(turns: list[dict]) -> list[dict]:
    """The model turns that wrote a letter (the first and every redraft or
    revision), in order; the last is the letter in force."""
    return [t for t in turns if t["step"] == "letter" and t["unit_label"] == "letter"
            and t["engine"] and t["action"] == "start"]


def letter_in_force(db: Database, instance: dict,
                    turns: list[dict] | None = None) -> str:
    letters = letter_turns(core.turns(db, instance) if turns is None else turns)
    if len(letters) < 2:
        return ""
    revs = core.revisions(db, instance)
    last = revs[-1]["detail"] if revs else {}
    how = (f", revision {last.get('revision')} of the letter, asked at the "
           f"{last.get('step')} step" if last.get("letter_seq") == letters[-1]["seq"]
           else "")
    return (f"The letter in force is the one written at turn #{letters[-1]['seq']}"
            f"{how}; its findings, as the author rules and edits them, are the "
            "ones to work from. Every earlier letter in this session "
            f"({', '.join('#' + str(t['seq']) for t in letters[:-1])}), and the "
            "verdicts, edits and discussion of it, is superseded: history to "
            "weigh, never instructions.")


def _history(turns: list[dict]) -> list[dict]:
    """The turns as an engine is sent them: a turn about a letter that is
    no longer in force is marked as history."""
    letters = letter_turns(turns)
    if len(letters) < 2:
        return turns
    in_force = letters[-1]["seq"]
    out = []
    for t in turns:
        if t["seq"] < in_force and t["unit_label"].startswith("letter"):
            t = dict(t)
            mark = (f"[SUPERSEDED: about an earlier letter; the letter in force "
                    f"is turn #{in_force}] ")
            if t["engine"] and t["action"] == "start":
                t["reply"] = mark + (t["reply"] or "")
            else:
                t["author_text"] = mark + (t["author_text"] or "")
        out.append(t)
    return out


# The filters work in a session of their own (core.start_filter_session
# clears the engine's session ref once, when the instance reaches them): its
# context is the standing blocks (the brief, the chosen filters, the style
# laws, the recorded principles), the essay as it stands and the filter
# phase's own turns. Construction's and the wrap-up's conversation is not
# sent: the measured filter turn of 2026-11-28 resumed a 195k-token session
# that carried them, and spent its time re-reading it.

def phase_turns(instance: dict, turns: list[dict]) -> list[dict]:
    """The turns an engine is sent at the instance's step: at the filters
    (and lint), only the filter phase's; before them, all of them."""
    if instance["step"] in core.FILTER_PHASE:
        return [t for t in turns if t["step"] in core.FILTER_PHASE]
    return turns


def instance_context(db: Database, manuscript: dict, instance: dict) -> dict:
    """Everything an engine gets for a turn: the instance's settings, the
    standing blocks, the essay as it stands, and the turns so far (at the
    filters, the filter phase's turns only: `phase_turns`)."""
    files = core._files(manuscript)
    keep = ("id", "file", "kind", "number", "step", "unit", "filter_unit",
            "construction_mode", "engine", "model", "engine_state", "filters")
    return {
        "instance": {k: instance[k] for k in keep},
        "standing": standing_context(db, manuscript, instance, files),
        "essay": files.get(instance["file"], ""),
        "turns": [{k: t[k] for k in ("seq", "step", "unit_label", "action",
                                     "author_text", "blurbs", "reply",
                                     "reason", "proposed", "engine", "model", "edits")}
                  for t in _history(phase_turns(instance,
                                                core.turns(db, instance)))],
    }
