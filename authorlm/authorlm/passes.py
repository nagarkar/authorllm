"""The critique pass — essay-by-essay edit machinery (design §5–§7).

Per essay: propose → triage (verdicts only) → diff-write to the Doc →
the pause (author post-edits) → explicit resolve → rebuild summary →
advance. The file is only ever pristine or fully resolved.

This module owns the state machine, the preflight gate, the context
package, the output contract with echo validation, staging as
doc_threads (origin_type='critique'), triage verdicts, and the resolve /
rollback logic. Drive I/O is delegated to gdocs (CLI-gated, never MCP).
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from .concepts import scoped_concepts
from .db import Database, ko_fields, loads
from .llm import LLMClient, resolve_temperature
from . import summaries as sums
from . import form_grammar
from .context import Input, ensure_for

PROMPT_PATH = Path(__file__).parent / "prompts" / "editor.md"
ESSAY_STATES = ("pending", "proposed", "triaged", "written", "resolved",
                "skipped")
ECHO_WORDS = 5


def editor_prompt() -> str:
    return PROMPT_PATH.read_text(encoding="utf-8")


def editor_llm(config: dict) -> LLMClient:
    """The frontier-tier client for editorial judgment. `[critique]
    editor_model` overrides the general `[llm] model`. `[critique]
    temperature` (AE-3), if set, likewise overrides `[llm]
    temperature`/the constant — resolve_temperature (llm.py) is the one
    place that fallback chain is written."""
    llm = LLMClient(config)
    llm.purpose = "critique.editor"         # the usage ledger's key (AP)
    override = (config.get("critique", {}) or {}).get("editor_model")
    if override:
        llm.model = override
    llm.temperature = resolve_temperature(config, "critique")
    return llm


# ------------------------------------------------------------ pass rows

def active_pass(db: Database, manuscript_id: str) -> dict | None:
    row = db.one("SELECT * FROM critique_passes WHERE manuscript_id = ? "
                 "AND status = 'active'", (manuscript_id,))
    return dict(row) if row else None


def ensure_pass(db: Database, manuscript_id: str, source_id: str) -> dict:
    """One active pass per manuscript; created lazily by the first run."""
    existing = active_pass(db, manuscript_id)
    if existing:
        return existing
    row = ko_fields("cp")
    row.update(manuscript_id=manuscript_id, source_id=source_id, cursor=0,
               essay_state="{}", pinned_versions="{}", status="active")
    db.insert("critique_passes", row)
    return row


def essay_state(pass_row: dict, file: str) -> str:
    return loads(pass_row["essay_state"], {}).get(file, "pending")


def set_essay_state(db: Database, pass_row: dict, file: str,
                    state: str) -> None:
    assert state in ESSAY_STATES, state
    states = loads(pass_row["essay_state"], {})
    states[file] = state
    db.update("critique_passes", pass_row["id"],
              {"essay_state": json.dumps(states)})
    pass_row["essay_state"] = json.dumps(states)


def pin_version(db: Database, pass_row: dict, file: str,
                version_id: str) -> None:
    pins = loads(pass_row["pinned_versions"], {})
    pins[file] = version_id
    db.update("critique_passes", pass_row["id"],
              {"pinned_versions": json.dumps(pins)})
    pass_row["pinned_versions"] = json.dumps(pins)


def pinned_version(pass_row: dict, file: str) -> str | None:
    return loads(pass_row["pinned_versions"], {}).get(file)


def status(db: Database, manuscript: dict) -> dict:
    """The pass at a glance: per-essay state in reading order, cursor,
    staged-proposal counts."""
    p = active_pass(db, manuscript["id"])
    order = [f for f, _ in sums.units(manuscript)]
    rows = []
    for i, f in enumerate(order):
        st = essay_state(p, f) if p else "pending"
        counts = {}
        if p:
            for r in db.all(
                    "SELECT state, COUNT(*) AS n FROM doc_threads WHERE "
                    "manuscript_id = ? AND origin_type = 'critique' AND "
                    "file = ? GROUP BY state", (manuscript["id"], f)):
                counts[r["state"]] = r["n"]
        rows.append({"index": i, "file": f, "state": st, "threads": counts,
                     "at_cursor": bool(p) and p["cursor"] == i})
    return {"pass": p, "essays": rows,
            "cursor_file": order[p["cursor"]] if p and p["cursor"] < len(order)
            else None}


# ------------------------------------------------------- scope & gate

def toc_ancestors(manuscript: dict, file: str) -> list[str]:
    """The file's parent chain from toc.toml, nearest first."""
    from .revisions import read_manuscript_files
    from .structure import _toc_chapters, TOC_FILENAME

    files = read_manuscript_files(Path(manuscript["path"]))
    parents = {c["file"]: c.get("parent")
               for c in _toc_chapters(files.get(TOC_FILENAME) or "")}
    chain, cur = [], parents.get(file)
    while cur and cur not in chain:
        chain.append(cur)
        cur = parents.get(cur)
    return chain


def scope_chain(manuscript: dict, file: str) -> list[str | None]:
    """file, its toc ancestors, then None (manuscript-wide)."""
    return [file, *toc_ancestors(manuscript, file), None]


# The one ordering of the scope tiers, from most specific to least.
# `scope_tier` produces these words, so the rank that sorts them lives
# beside it rather than being spelled once in `api` (primary selection)
# and again in `writing` (block A's INTENTS section) — two copies of the
# same fact, one of which is inside the byte-stability guarantee. Both
# import it from here; `passes` imports neither of them.
# "outside" is not a derived tier: it is what an intent the author named
# explicitly gets when its scope does not cover this file.
INTENT_TIER_RANK = {"file": 0, "chapter": 1, "manuscript": 2, "outside": 3}
UNKNOWN_TIER_RANK = 9


def scope_tier(manuscript: dict, file: str,
               scope: str | None) -> str | None:
    """Where a scope sits relative to this file: `file`, `chapter` (any
    toc ancestor, however many levels up), or `manuscript` (no scope at
    all). None when the scope names a file this one is not under — an
    intent the author reached for explicitly, which is legitimate and is
    noted rather than refused (design-intent-scope §1.3)."""
    if scope is None:
        return "manuscript"
    chain = scope_chain(manuscript, file)
    if scope not in chain:
        return None
    return "file" if chain.index(scope) == 0 else "chapter"


def scope_specificity(manuscript: dict, file: str,
                      scope: str | None) -> int:
    """How specific a scope is to this file — smaller is more specific.
    The chain is already ordered nearest-first, so the nearest chapter
    ancestor beating a further one is free."""
    chain = scope_chain(manuscript, file)
    return chain.index(scope) if scope in chain else len(chain)


def intents_in_scope(db: Database, manuscript: dict, file: str,
                     status: str = "active") -> list[dict]:
    chain = scope_chain(manuscript, file)
    rows = db.all(
        "SELECT * FROM declared_intents WHERE manuscript_id = ? AND status = ?",
        (manuscript["id"], status))
    return [dict(r) for r in rows if r["scope"] in chain]


def intents_block(db: Database, manuscript: dict, file: str) -> str:
    """The active intents whose scope covers this essay — tier label and
    statement only, sorted by tier rank then statement.

    Labelled the way `beat-draft.md` labels it: a goal governs SELECTION
    AND EMPHASIS, never grounding — and here, never attribution either.
    A metaphor filter genuinely benefits from knowing what the author is
    trying to do with the book. Crediting the sweep to that goal is a
    different thing entirely, and this pass does not do it."""
    rows = intents_in_scope(db, manuscript, file, "active")
    entries = []
    for row in rows:
        tier = scope_tier(manuscript, file, row["scope"]) or "outside"
        entries.append((INTENT_TIER_RANK.get(tier, UNKNOWN_TIER_RANK),
                        row["statement"], tier))
    entries.sort(key=lambda e: (e[0], e[1]))
    return "\n".join(f"- [{tier}] {statement}"
                     for _rank, statement, tier in entries)


def preflight(db: Database, manuscript: dict, file: str,
              pass_row: dict | None = None) -> dict:
    """The homework check: anything unconfirmed touching this essay's
    contract. The pass refuses to run while any exist (design §5.1);
    --force runs WITHOUT them — unconfirmed items never enter the
    context package under any flag.

    Candidate beliefs: only those seeded SINCE THIS PASS BEGAN count
    (the pass's own verdicts distil into candidates the author should
    ratify before the next essay). The manuscript's long tail of older
    candidates was never gate material — a live record carries a hundred
    of them, and a literal reading would make every run refuse forever."""
    from .styles import guide_chain

    mid = manuscript["id"]
    since = pass_row["created_at"] if pass_row else None
    proposed_intents = intents_in_scope(db, manuscript, file, "proposed")
    guides = [g["id"] for g in guide_chain(db, mid, file)]
    proposed_elements = [dict(r) for r in db.all(
        "SELECT * FROM style_laws WHERE manuscript_id = ? AND "
        "status = 'proposed' AND (file = ? OR guide_id IN (%s))"
        % ",".join("?" * len(guides)) if guides else
        "SELECT * FROM style_laws WHERE manuscript_id = ? AND "
        "status = 'proposed' AND file = ?",
        (mid, file, *guides) if guides else (mid, file))]
    candidate_beliefs = [dict(r) for r in db.all(
        "SELECT * FROM editorial_beliefs WHERE manuscript_id = ? AND "
        "status = 'candidate' AND created_at >= ?",
        (mid, since or "9999"))]
    blockers = {"proposed_intents": proposed_intents,
                "proposed_elements": proposed_elements,
                "candidate_beliefs": candidate_beliefs}
    return {"clear": not any(blockers.values()), **blockers}


def summaries_ready(db: Database, manuscript: dict, file: str,
                    placement: str | None = None, capture=None) -> dict:
    """Missing summaries, a stale (source_hash) one, or a deprecated one
    anywhere in the before/after context blocks the run; upstream_stale
    is tolerated. A deprecated row belongs to an essay that left the toc
    and returned (summaries._state): the DB says it is not a live
    summary, so it is no more readable than a stale one.

    `placement` is the drafting gate's case (design §12.4 item 3): the
    context of an essay whose toc entry is not committed yet. It also
    validates the placement, so `write start --after <nonsense>` is
    refused here — before anything is truncated.

    `capture` is the caller's single snapshot of the manuscript's context
    text (summaries.capture). Passing it is what makes the gate judge
    EXACTLY the text the context assembled afterwards will carry — a
    second read here could see a parallel session's truncation and open a
    window between the two."""
    before, after = sums.before_after(db, manuscript, file,
                                      placement=placement, capture=capture)
    entries = before + after
    missing = [e["file"] for e in entries if e["state"] == "missing"]
    stale = [e["file"] for e in entries if e["state"] == "stale"]
    deprecated = [e["file"] for e in entries if e["state"] == "deprecated"]
    # In-flight entries (design §14.2) are ACCEPTED — `rewriting` serves
    # the pre-rewrite summary, `unwritten` serves nothing and says so —
    # but they are reported, because both callers must warn about them
    # and one of them changes its refusal wording when a refused file is
    # also in flight. Both gates read this one function, so they cannot
    # drift apart about a row.
    refused = set(missing) | set(stale) | set(deprecated)
    inflight = [e["file"] for e in entries if e.get("in_flight")]
    return {"ok": not missing and not stale and not deprecated,
            "missing": missing, "stale": stale, "deprecated": deprecated,
            "inflight": inflight,
            "inflight_refused": [f for f in inflight if f in refused],
            "before": before, "after": after}


def summaries_message(ready: dict, pass_name: str) -> str:
    """The precise refusal for a blocked `summaries_ready` — names every
    offending file and the one command that fixes it. Shared so the
    drafting gate (api.write_start) and the edit pass refuse in the same
    words; there is no --force for either (a lie about the text is not
    something an author can consent past)."""
    parts = []
    if ready["missing"]:
        parts.append(f"missing summaries: {', '.join(ready['missing'])}")
    if ready["stale"]:
        parts.append("stale summaries (text changed): "
                     f"{', '.join(ready['stale'])}")
    if ready["deprecated"]:
        parts.append("deprecated summaries (the essay left the toc and came "
                     f"back): {', '.join(ready['deprecated'])}")
    message = ("; ".join(parts) + " — run 'summarize rebuild' first "
               f"(the {pass_name} will not read a lie about the text).")
    # Without this, "run summarize rebuild" reads, for a file that is
    # mid-rewrite, like an instruction to summarize the placeholder. It
    # does not: the rebuild reads the pinned version. Say so, or the
    # remedy looks destructive and the author will not run it.
    flying = ready.get("inflight_refused") or []
    if flying:
        message += (f" {', '.join(flying)} is mid-rewrite: the rebuild will "
                    "summarize its PRE-REWRITE text from the writeup's "
                    "pinned version, not the placeholder on disk.")
    return message


# ---------------------------------------------------- context package

def paragraphs_of(text: str, hidden=None) -> list[str]:
    """The essay's units. A unit is a paragraph PLUS any full-line
    `[Voice:]` tags immediately above it (audiobook-pipeline-design
    §5.4): the tag is metadata of the paragraph it casts, so a casting
    proposal is a whole-unit replacement — tag line and unchanged
    paragraph — and the rule that a filter never inserts stands. A
    trailing tag with nothing below it stays its own unit.

    A comic strip's units are the words of its live lines instead
    (`comic.live_lines`): `hidden` is the set of panel keys its layout
    file hides, and a caller holding the file's path passes it through
    `file_units`, so a producer and the staging door count the same
    units."""
    from . import comic
    from .export import VOICE_LINE
    from .revisions import _paragraphs

    if comic.is_strip_text(text):
        return [line["words"] for line in comic.live_lines(text, hidden or ())]
    units = _paragraphs(text)
    out: list[str] = []
    carry: list[str] = []
    for unit in units:
        if all(VOICE_LINE.match(line) for line in unit.split("\n")):
            carry.append(unit)
            continue
        out.append("\n\n".join(carry + [unit]) if carry else unit)
        carry = []
    out.extend(carry)
    return out


def strip_hidden(root, rel: str, text: str) -> set[str] | None:
    """The panel keys a strip's layout file hides, or None for a file that
    is not a strip."""
    from . import comic
    if not comic.is_strip_text(text):
        return None
    return comic.hidden_keys(Path(root), Path(rel).stem)


def file_units(root, rel: str, text: str) -> list[str]:
    """`paragraphs_of` for file `rel` of the manuscript at `root`: a strip's
    hidden panels (its layout file, beside the art) are left out."""
    return paragraphs_of(text, strip_hidden(root, rel, text))


def strip_lines(root, rel: str, text: str) -> list[dict]:
    """A strip's live lines (`comic.live_lines`, hidden panels left out),
    one per unit of `file_units`; [] for a file that is not a strip."""
    from . import comic
    hidden = strip_hidden(root, rel, text)
    return [] if hidden is None else comic.live_lines(text, hidden)


def echo_of(paragraph: str) -> str:
    return " ".join(paragraph.split()[:ECHO_WORDS])


def learnings(db: Database, pass_row: dict) -> list[str]:
    """Verdict evidence recorded earlier in this pass, newest last."""
    rows = db.all(
        "SELECT target, signal FROM evidence WHERE manuscript_id = ? AND "
        "evidence_type = 'critique_edit' AND created_at >= ? "
        "ORDER BY created_at", (pass_row["manuscript_id"],
                                pass_row["created_at"]))
    return [f"{r['signal']}: {r['target']}" for r in rows][-40:]


# The edit pass's declaration (summary-hierarchy-design.md ruling 10,
# §6.7): what it reads, as `context.Input` members. The first seven are
# the blocks it always had; SECTION_OUTLINE (the target's own argument map)
# and REFERENCED_SECTIONS (the text of other essays' sections the target
# refers back to) are what §6.0 found it lacking. Changing what the editor
# sees is a change to this tuple, not to the assembler.
INPUTS = (Input.STYLE_LAW, Input.VALIDATED_BELIEFS, Input.INTENTS,
          Input.CONCEPT_SLICE, Input.PRIOR_RUNS, Input.ESSAY_SUMMARIES,
          Input.ESSAY_TEXT, Input.SECTION_OUTLINE, Input.REFERENCED_SECTIONS)

# Of those, the blocks `input_blocks.supply` renders for this pass; the rest
# are assembled below as they always were (their shape is what the HTTP
# stubs in the tests and the editor prompt describe) and move onto
# `supply` as that module takes their renderers.
SUPPLIED = (Input.SECTION_OUTLINE, Input.REFERENCED_SECTIONS)


def build_context(db: Database, manuscript: dict, file: str,
                  pass_row: dict, force: bool = False, llm=None) -> dict:
    """Assemble everything the editor model sees. Raises with a precise
    message when the gate or the summaries block the run.

    `llm` (a `summaries.clients` dict, or one client) is what makes the
    summaries lazy (ruling 3, ruling 9): every level the declaration reads
    is brought up to date first, each printing its cost line, and the
    summaries gate below then has nothing to block on. Without it the
    stored rows are judged as they are and a stale one still blocks, as
    the pass has always done."""
    from .styles import render as render_style
    from . import input_blocks
    from .structure import decline_owner_edits

    decline_owner_edits(manuscript["path"], file, "the critique pass")
    gate = preflight(db, manuscript, file, pass_row)
    if not gate["clear"] and not force:
        raise RuntimeError(_gate_message(gate))
    # ONE capture for this whole invocation: the in-flight check, the
    # summaries gate, and the paragraph list the editor model actually
    # edits all read it. Separate reads would let a parallel session
    # change an essay between the gate passing and the context being
    # built, which is precisely the lie the gate exists to prevent.
    capture = sums.capture(db, manuscript)
    texts, _unlisted, inflight_now = capture
    # The essay this pass would edit is itself mid-rewrite: what is on
    # disk is the placeholder, not the essay, so the editor model would
    # be handed a marker as "the text" and would propose edits to it.
    # build_context mutates nothing, so the order here is free.
    if file in inflight_now:
        raise RuntimeError(
            f"{file} is being rewritten right now by an active writeup — "
            f"what is on disk is a placeholder, not the essay, so an edit "
            f"pass over it would propose edits to a marker. Finish the "
            f"writeup ('write complete') or put the old essay back "
            f"('write abandon'). To refresh its summary from the pinned "
            f"pre-rewrite text meanwhile: 'summarize rebuild {file}'.")
    if file not in texts:
        raise LookupError(f"'{file}' is not in the manuscript's reading order")
    if llm is not None:
        ensure_for(db, manuscript, file, list(INPUTS), llm)
        # The rebuild wrote rows; the gate must judge the text it captured
        # against the rows as they are now, so the capture is retaken.
        capture = sums.capture(db, manuscript)
        texts, _unlisted, inflight_now = capture
    ready = summaries_ready(db, manuscript, file, capture=capture)
    if not ready["ok"]:
        raise RuntimeError(summaries_message(ready, "edit pass"))
    # Disk text for the target: the refusal above has already proved this
    # file is not in flight, so the capture carries no overlay for it.
    paragraphs = paragraphs_of(texts[file])
    intents = intents_in_scope(db, manuscript, file, "active")
    beliefs = [dict(r) for r in db.all(
        "SELECT * FROM editorial_beliefs WHERE manuscript_id = ? AND "
        "status = 'validated' ORDER BY confidence DESC", (manuscript["id"],))]
    try:
        concepts = scoped_concepts(db, manuscript, file=file)
    except LookupError:
        concepts = {"nodes": [], "edges": []}
    return {
        "file": file, "paragraphs": paragraphs,
        "style": render_style(db, manuscript["id"], file),
        "intents": intents, "beliefs": beliefs, "concepts": concepts,
        "before": ready["before"], "after": ready["after"],
        "inflight": ready["inflight"],
        "learnings": learnings(db, pass_row),
        "blocks": input_blocks.supply(db, manuscript, file, list(SUPPLIED),
                                      capture=capture),
        "gate": gate, "forced": force and not gate["clear"],
    }


def _gate_message(gate: dict) -> str:
    lines = ["preflight: unconfirmed items touch this essay's contract — "
             "triage them first ('critique triage --scope …'), or --force "
             "to run WITHOUT them (they will not be in the pass either way)."]
    for it in gate["proposed_intents"]:
        lines.append(f"  proposed intent [{it['id'][:8]}] "
                     f"({it['scope'] or 'manuscript'}): "
                     f"{it['statement'][:80]}")
    for el in gate["proposed_elements"]:
        lines.append(f"  proposed style element [{el['id'][:8]}]: "
                     f"{el['statement'][:80]}")
    for pol in gate["candidate_beliefs"]:
        lines.append(f"  candidate belief [{pol['id'][:8]}]: "
                     f"{pol['statement'][:80]}")
    return "\n".join(lines)


def render_user_message(ctx: dict) -> str:
    """The prompt's user turn, in the order the system prompt promises."""
    def block(title, body):
        return f"=== {title} ===\n{body.strip() or '(none)'}\n"

    intents = "\n".join(
        f"- [{i['id']}] ({i['scope'] or 'manuscript-wide'}) {i['statement']}"
        for i in ctx["intents"])
    beliefs = "\n".join(f"- {p['statement']}" for p in ctx["beliefs"])
    concepts = "\n".join(
        f"- {n['name']}" + (f" — {n['notes']}" if n.get("notes") else "")
        for n in ctx["concepts"].get("nodes", []))
    learn = "\n".join(f"- {line}" for line in ctx["learnings"])
    before = "\n\n".join(f"[{e['file']}]\n{e['summary']}"
                         for e in ctx["before"] if e["summary"])
    after = "\n\n".join(f"[{e['file']}]\n{e['summary']}"
                        for e in ctx["after"] if e["summary"])
    essay = "\n\n".join(f"[{n}] {p}" for n, p in
                        enumerate(ctx["paragraphs"], 1))
    blocks = ctx.get("blocks") or {}
    return "\n".join([
        block("STYLE GUIDE", ctx["style"]),
        block("POLICIES", beliefs),
        block("INTENTS", intents),
        block("CONCEPTS", concepts),
        block("LEARNINGS (this pass)", learn),
        block("BOOK CONTEXT — BEFORE", before),
        block("BOOK CONTEXT — AFTER", after),
        block("OUTLINE — this essay's sections",
              blocks.get(Input.SECTION_OUTLINE, "")),
        block("REFERENCED SECTIONS — text this essay refers back to",
              blocks.get(Input.REFERENCED_SECTIONS, "")),
        block(f"THE ESSAY — {ctx['file']} ({len(ctx['paragraphs'])} "
              "paragraphs)", essay),
    ])


# ------------------------------------------------- output validation

class ContractError(ValueError):
    """The model's response violated the output contract; the whole
    response is discarded (never partially applied)."""


def validate_output(raw: dict, paragraphs: list[str]) -> dict:
    """Echo-validated parse. Returns {edits, insertions, suggestions}
    where every edit carries verbatim `old` from the SOURCE paragraph."""
    if not isinstance(raw, dict):
        raise ContractError("response is not a JSON object")
    items = raw.get("paragraphs")
    if not isinstance(items, list) or len(items) != len(paragraphs):
        raise ContractError(
            f"expected {len(paragraphs)} paragraph entries, got "
            f"{len(items) if isinstance(items, list) else 'none'}")
    edits = []
    for i, (item, src) in enumerate(zip(items, paragraphs), 1):
        if not isinstance(item, dict):
            raise ContractError(f"paragraph entry {i} is not a JSON object")
        if item.get("n") != i:
            raise ContractError(f"entry {i} has n={item.get('n')}")
        want = echo_of(src)
        got = " ".join(str(item.get("echo", "")).split())
        if got != want:
            raise ContractError(
                f"paragraph {i} echo mismatch: expected «{want}», got «{got}»")
        action = item.get("action")
        if action == "keep":
            continue
        if action != "replace":
            raise ContractError(f"paragraph {i}: unknown action '{action}'")
        new = item.get("new")
        if not isinstance(new, str):
            raise ContractError(f"paragraph {i}: replace without 'new'")
        new = new.strip()
        if new == src:
            continue  # a no-op replace is a keep
        edits.append({"n": i, "old": src, "new": new,
                      "why": str(item.get("why") or "").strip(),
                      "intent_id": item.get("intent_id") or None})
    raw_ins = raw.get("insertions") or []
    if not isinstance(raw_ins, list):
        raise ContractError("insertions is not a JSON array")
    raw_sug = raw.get("suggestions") or []
    if not isinstance(raw_sug, list):
        raise ContractError("suggestions is not a JSON array")
    insertions = []
    for k, ins in enumerate(raw_ins, 1):
        if not isinstance(ins, dict):
            raise ContractError(f"insertion {k} is not a JSON object")
        after = ins.get("after")
        if not isinstance(after, int) or not 0 <= after <= len(paragraphs):
            raise ContractError(f"insertion after={after} out of range")
        new = str(ins.get("new") or "").strip()
        if not new:
            raise ContractError("insertion without text")
        insertions.append({"after": after, "new": new,
                           "why": str(ins.get("why") or "").strip(),
                           "intent_id": ins.get("intent_id") or None})
    suggestions = []
    for k, s in enumerate(raw_sug, 1):
        if not isinstance(s, dict):
            raise ContractError(f"suggestion {k} is not a JSON object")
        text = str(s.get("text") or "").strip()
        if text:
            suggestions.append({"kind": s.get("kind") or "other",
                                "text": text,
                                "intent_id": s.get("intent_id") or None})
    return {"edits": edits, "insertions": insertions,
            "suggestions": suggestions}


def run_editor(llm: LLMClient, ctx: dict, retries: int = 2) -> dict:
    """Call the editor model; on a contract violation, retry with the
    violation named. The raw responses are never partially used."""
    system = editor_prompt()
    user = render_user_message(ctx)
    last_err = None
    for attempt in range(retries + 1):
        prompt = user if not last_err else (
            user + f"\n\n=== YOUR PREVIOUS RESPONSE WAS REJECTED ===\n"
            f"{last_err}\nReturn the complete corrected JSON.")
        raw = llm.complete_json(system, prompt)
        if raw is None:
            raise RuntimeError("editor returned nothing (LLM disabled or "
                               "call failed)")
        try:
            return validate_output(raw, ctx["paragraphs"])
        except ContractError as err:
            last_err = str(err)
    raise ContractError(f"editor failed the contract {retries + 1} times: "
                        f"{last_err}")


# ---------------------------------------------------------- staging

def stage(db: Database, manuscript: dict, pass_row: dict, file: str,
          result: dict) -> dict:
    """Stage validated output: edits and insertions as doc_threads rows
    (origin_type critique, ordinal-keyed so re-runs replace cleanly);
    suggestions as PROPOSED system-sourced intents with lineage."""
    mid = manuscript["id"]
    prefix = f"{pass_row['id']}:{file}:"
    existing = {
        r["origin_id"]: dict(r) for r in db.all(
            "SELECT * FROM doc_threads WHERE manuscript_id = ? AND "
            "origin_type = 'critique' AND file = ? AND origin_id LIKE ?",
            (mid, file, prefix + "%"))
    }
    staged = []
    ordinal = 0
    seq = [(e["n"], 0, e) for e in result["edits"]] + \
          [(i["after"], 1, i) for i in result["insertions"]]
    seq.sort(key=lambda t: (t[0], t[1]))
    used: set[str] = set()
    for anchor, kind, item in seq:
        ordinal += 1
        origin_id = f"{prefix}{ordinal}"
        used.add(origin_id)
        meta = {"kind": "insert" if kind else "replace",
                "anchor_paragraph": anchor, "intent_id": item["intent_id"],
                "original_new": item["new"]}
        fields = {
            "proposed_old": "" if kind else item["old"],
            "proposed_new": item["new"],
            "note": item["why"], "state": "proposed",
            "our_reply_ids": "[]", "last_author_reply_id": None,
            "scope_kind": "file", "scope_ref": file,
            "metadata": json.dumps(meta),
        }
        # Re-runs must replace in place: origin_id is UNIQUE, so a soft
        # withdraw + insert collides with the withdrawn (or written) row.
        if origin_id in existing:
            prior = existing[origin_id]
            # A row still WRITTEN is a form the author is reading in the
            # Doc right now. Resetting it to 'proposed' would un-pend it
            # silently AND lift push_doc's critique gate on an essay whose
            # Doc still carries <<old>>{{new}} spans — the pause exists
            # precisely so a push cannot land there. 'cleaned' is a
            # finished pass and re-stages freely.
            if prior["state"] == "written":
                raise ValueError(
                    f"{file}: a critique edit at this anchor is already "
                    f"{prior['state']} in the Doc — resolve or roll back "
                    "the pass before re-staging it")
            db.update("doc_threads", prior["id"], fields)
            row = {**prior, **fields}
        else:
            row = ko_fields("dt")
            row.update(
                manuscript_id=mid, origin_type="critique",
                origin_id=origin_id, file=file, anchor_quote=None, **fields)
            db.insert("doc_threads", row)
        staged.append(row)
    for oid, row in existing.items():
        if oid not in used and row["state"] in ("proposed", "accepted",
                                                  "rejected"):
            db.update("doc_threads", row["id"], {"state": "withdrawn"})
    suggestions = []
    system_src = db.source("system")
    for s in result["suggestions"]:
        from . import sessions
        intent = sessions.declare_intent(
            db, mid, f"[{s['kind']}] {s['text']}", scope=file,
            status="proposed", source_id=system_src)
        db.update("declared_intents", intent["id"], {"metadata": json.dumps(
            {"lineage": {"pass_id": pass_row["id"], "file": file,
                         "intent_id": s["intent_id"]}})})
        suggestions.append(dict(db.one(
            "SELECT * FROM declared_intents WHERE id = ?", (intent["id"],))))
    set_essay_state(db, pass_row, file, "proposed")
    return {"staged": staged, "suggestions": suggestions}


def staged_threads(db: Database, manuscript_id: str, file: str,
                   states=("proposed", "accepted", "rejected"),
                   origin_type: str = "critique") -> list[dict]:
    """Staged edits for one file, by PRODUCER (filter-pass design §2.2).

    `origin_type` defaults to today's literal, so every existing caller
    is byte-for-byte unchanged. It is the one origin-aware line in the
    settle flow: `compose_marked_text`, `final_text_from_marked` and
    `verdict` read only thread fields and never the producer."""
    rows = db.all(
        "SELECT * FROM doc_threads WHERE manuscript_id = ? AND "
        "origin_type = ? AND file = ? AND state IN (%s) "
        "ORDER BY created_at, id" % ",".join("?" * len(states)),
        (manuscript_id, origin_type, file, *states))
    return [dict(r) for r in rows]


# ---------------------------------------------------------- verdicts

def _edit_evidence(db: Database, manuscript_id: str, thread: dict,
                   signal: str, explanation: str | None = None,
                   evidence_type: str = "critique_edit") -> None:
    """One edit verdict as evidence. `episode_id=None` is the door's
    standing precedent and not an oversight: an edit verdict is evidence
    with no episode, because an episode records work in service of a
    declared GOAL and a hygiene verdict serves none (filter-pass §1.8).

    `evidence_type` names the producer — `critique_edit` or
    `filter_edit` — and defaults to today's literal, so no existing
    caller changes. Explained rejections still reach belief learning
    either way: that path runs off the evidence stream and the author's
    words, never off an episode."""
    from .normalize import clamp

    target = f"{thread['file']}: «{clamp(thread['proposed_old'] or '(insertion)')}»"
    if signal == "revised":
        meta = loads(thread.get("metadata"), {}) or {}
        target += (f" — proposal «{clamp(meta.get('original_new', ''))}» "
                   f"became «{clamp(thread['proposed_new'] or '')}»")
    if explanation:
        target += f" — {explanation}"
    ev = ko_fields("ev")
    ev.update(manuscript_id=manuscript_id, episode_id=None,
              evidence_type=evidence_type, signal=signal,
              target=target[:400], supports_belief=None, weight="high")
    if explanation:
        ev["metadata"] = json.dumps({"explanation": explanation})
    db.insert("evidence", ev)


def verdict(db: Database, manuscript_id: str, thread: dict, decision: str,
            text: str | None = None,
            evidence_type: str = "critique_edit") -> dict:
    """accept | reject (text = author's reason) | revise (text = author's
    wording) | undo (back to proposed). Verdicts are recorded only —
    nothing touches file or Doc until diff-write. Undo is free.

    `evidence_type` is passed straight down to `_edit_evidence`; it
    defaults to today's literal, so the critique pass is unchanged."""
    if decision == "undo":
        meta = loads(thread.get("metadata"), {}) or {}
        original = meta.get("original_new", thread["proposed_new"])
        db.update("doc_threads", thread["id"],
                  {"state": "proposed", "proposed_new": original})
        _edit_evidence(db, manuscript_id, thread, "undone",
                       evidence_type=evidence_type)
        return {"state": "proposed"}
    if thread["state"] not in ("proposed", "accepted", "rejected"):
        raise ValueError(f"thread is {thread['state']} — verdicts apply "
                         "only before diff-write")
    if decision == "accept":
        db.update("doc_threads", thread["id"], {"state": "accepted"})
        _edit_evidence(db, manuscript_id, thread, "accepted",
                       evidence_type=evidence_type)
        return {"state": "accepted"}
    if decision == "reject":
        db.update("doc_threads", thread["id"], {"state": "rejected"})
        _edit_evidence(db, manuscript_id, thread, "rejected", text,
                       evidence_type=evidence_type)
        return {"state": "rejected"}
    if decision == "revise":
        if not text:
            raise ValueError("revise needs the author's wording")
        db.update("doc_threads", thread["id"],
                  {"state": "accepted", "proposed_new": text})
        fresh = dict(db.one("SELECT * FROM doc_threads WHERE id = ?",
                            (thread["id"],)))
        _edit_evidence(db, manuscript_id, fresh, "revised",
                       evidence_type=evidence_type)
        return {"state": "accepted"}
    raise ValueError(f"unknown decision '{decision}'")


def mark_triaged(db: Database, pass_row: dict, file: str) -> None:
    set_essay_state(db, pass_row, file, "triaged")


# ------------------------------------------------- local apply/rollback

def compose_marked_text(text: str, threads: list[dict]) -> str:
    """The essay text with every thread it is GIVEN rendered as its
    pending form — what the Doc tab shows during the pause. Pure
    function; the push and the tests share it. Replaces are located
    verbatim (law); insertions go after their anchor paragraph
    (0 = before the first).

    EVERY thread handed in is composed. The caller chooses the set —
    `critique write` and the local settle send accepted threads; 
    `filter push` sends proposed and accepted, because on the Doc road
    the tab IS the review. A state filter here would silently skip the
    drift check for untriaged proposals: with a twin (or any later
    substring match of `proposed_old`) still on disk, the surgical
    writer would then plant the form on the wrong paragraph and settle
    would corrupt the manuscript.

    Illustration embed lines are peeled before the drift check: proposals
    are staged against observation text (embeds stripped), while the
    local file still carries `![](_illustrations/…)` glued under the tag.
    Comparing against the live paragraph verbatim refused every
    illustration-unit edit on the local road and blocked mixed batches."""
    from . import comic
    from .revisions import peel_embed_suffix

    if comic.is_strip_text(text):
        return _compose_strip(text, threads)
    paragraphs = paragraphs_of(text)
    by_para: dict[int, list[dict]] = {}
    for t in threads:
        meta = loads(t.get("metadata"), {}) or {}
        by_para.setdefault(meta.get("anchor_paragraph", 0), []).append(t)
    out = []
    for n, para in enumerate(paragraphs, 1):
        # a replace of paragraph n
        for t in by_para.get(n, []):
            if (loads(t.get("metadata"), {}) or {}).get("kind") == "replace":
                core, embed_suffix = peel_embed_suffix(para)
                if t["proposed_old"] != core:
                    raise ValueError(
                        f"paragraph {n} no longer matches its proposal — the "
                        "text drifted since the pass; re-run 'critique run'")
                # Keep the live embed outside the form so resolve leaves
                # the author's pick in place (capture_embeds cannot read
                # a tag wrapped in <<>>{{}}).
                para = (form_grammar.render_pending(t["proposed_old"], t["proposed_new"])
                        + embed_suffix)
        out.append(para)
        for t in by_para.get(n, []):
            if (loads(t.get("metadata"), {}) or {}).get("kind") == "insert":
                out.append(form_grammar.render_insertion(t["proposed_new"]))
    head = [form_grammar.render_insertion(t["proposed_new"]) for t in by_para.get(0, [])
            if (loads(t.get("metadata"), {}) or {}).get("kind") == "insert"]
    return "\n\n".join(head + out) + "\n"


def _compose_strip(text: str, threads: list[dict]) -> str:
    """`compose_marked_text` for a comic strip: each thread's form goes on
    its own line (`metadata.strip`), around the line's words only, and every
    other byte of the file stays as it is. A thread that is not a
    replacement of one line's words, or whose line no longer reads as it
    did, raises."""
    from . import comic

    rows = text.split("\n")
    edits = []
    for t in threads:
        meta = loads(t.get("metadata"), {}) or {}
        where = meta.get("strip")
        if meta.get("kind") != "replace" or not where:
            raise ValueError(
                "a form on a comic strip replaces the words of one line; "
                "this one adds text or names no line")
        line = comic.find_recorded(text, where)
        old = t["proposed_old"]
        at = int(where.get("at") or 0)
        if line is None or line["words"][at:at + len(old)] != old:
            raise ValueError(
                f"panel {int(where.get('panelIndex', 0)) + 1}, line "
                f"{int(where['n']) + 1} no longer matches its proposal — the "
                f"strip changed since the run; run it again")
        if any(e[0] == line["lineno"] for e in edits):
            raise ValueError(
                f"panel {line['panelIndex'] + 1}, line {line['n'] + 1} has two "
                f"forms; a strip line takes one at most")
        edits.append((line["lineno"], line["col"] + at, len(old), t))
    for lineno, col, width, t in sorted(edits, key=lambda e: (e[0], e[1]),
                                        reverse=True):
        row = rows[lineno - 1]
        rows[lineno - 1] = (row[:col]
                            + form_grammar.render_pending(t["proposed_old"],
                                                          t["proposed_new"])
                            + row[col + width:])
    return "\n".join(rows)


def _same_old_half(form_old: str, proposed_old: str) -> bool:
    """True when the form's old half is the thread's proposed_old, or the
    Doc export's rendered wrapping of it (`<<*term*>>` for staged `term`;
    same rule as `api.pair_external_forms`)."""
    if form_old == proposed_old:
        return True
    from .gdocs import rendered_text
    return rendered_text(form_old) == rendered_text(proposed_old)


def final_text_from_marked(marked: str,
                           written: list[dict] | None = None,
                           kinds: tuple[str, ...] = ("replace", "insert"),
                           local: str | None = None
                           ) -> tuple[str, list[dict]]:
    """Resolve: written forms keep their CURRENT {{new}} half (author
    post-edits win); any other pending REPLACE form on the tab (e.g. an
    open margin-thread proposal) collapses to OLD so resolve never
    silently approves foreign grammar. Returns (final_text, matched_forms).

    `kinds` restricts which forms are CONSIDERED, and defaults to both,
    so the critique pass can settle insertions. The local settle
    transport passes `("replace",)`: a filter never stages an insertion.

    `local` is the file as it is on disk, for a resolve that read `marked`
    from the Doc: a comic strip's landing must keep the file's lines, so
    an edit typed straight into the tab (a speaker changed, a line added)
    is stopped as surely as one made through a form.

    Insertions come from `form_grammar.pending_forms`, which lists own-line
    forms only — inline author `{{title}}` / `{{a, b}}` are not forms.
    Matching is content-first (`proposed_new`), then FIFO among the
    remaining insert threads for post-edited greens. Unmatched own-line
    inserts still collapse to the empty old half (foreign planted forms);
    unmatched replaces collapse to old."""
    forms = [f for f in form_grammar.pending_forms(marked) if f["kind"] in kinds]
    if not written:
        # No written threads: keep old for every REPLACE form. Prefer
        # strip_replacements over strip_pending so a stray unmatched
        # own-line `{{…}}` the author typed as its own paragraph is not
        # deleted when nothing was staged to approve.
        text = form_grammar.strip_replacements(marked)[0]
        _stop_strip_change(marked, text, local)
        return text, []
    unmatched = list(written)
    critique_forms = []
    keep_new: set[tuple[int, int]] = set()
    # Pass 1: exact matches (replaces by old half; inserts by new half).
    # Replaces also match when the export wrapped the struck old half in
    # emphasis — pair_external_forms already pairs those; landing must.
    for form in forms:
        match = None
        if form["kind"] == "replace":
            match = next((t for t in unmatched
                          if _same_old_half(form["old"], t["proposed_old"])),
                         None)
        elif form["kind"] == "insert":
            match = next((t for t in unmatched
                          if t["proposed_old"] == ""
                          and t["proposed_new"] == form["new"]), None)
        if match is None or match not in unmatched:
            continue
        unmatched.remove(match)
        critique_forms.append(form)
        keep_new.add((form["start"], form["end"]))
    # Pass 2: post-edited inserts — FIFO among remaining insert threads.
    insert_queue = [t for t in unmatched if t["proposed_old"] == ""]
    for form in forms:
        if form["kind"] != "insert" or (form["start"], form["end"]) in keep_new:
            continue
        if not insert_queue:
            break
        match = insert_queue.pop(0)
        if match not in unmatched:
            continue
        unmatched.remove(match)
        critique_forms.append(form)
        keep_new.add((form["start"], form["end"]))
    # Rebuild from the end so indices stay valid: matched → new, else → old.
    text = marked
    for form in sorted(forms, key=lambda f: f["start"], reverse=True):
        span = (form["start"], form["end"])
        replacement = (form["new"] if span in keep_new else form["old"])
        text = text[:form["start"]] + replacement + text[form["end"]:]
    _stop_strip_change(marked, text, local)
    return text, critique_forms


def _stop_strip_change(marked: str, final: str,
                       local: str | None = None) -> None:
    """A comic strip's landing keeps every line (`comic.shape_change`): a
    form whose words would add a line, empty one, or change a speaker is
    stopped here, before any caller writes the text. With `local` (the
    file on disk) the landing is held to the file's lines, so a change
    made in the tab outside any form is stopped too."""
    from . import comic
    if not (comic.is_strip_text(marked)
            or (local is not None and comic.is_strip_text(local))):
        return
    before = (local if local is not None
              else form_grammar.strip_replacements(marked)[0])
    change = comic.shape_change(before, final)
    if change:
        raise ValueError(comic.shape_message("The strip", change))


def _closest_paragraph(text: str, probe: str,
                       exclude: set[str] = frozenset()) -> str | None:
    """The paragraph of `text` most similar to `probe`, whitespace-
    normalized, or None when nothing comes close enough to trust
    (ratio < 0.5). The hand-resolution inference below uses it to
    locate the author's final wording for a form whose markers they
    removed themselves. `exclude` holds paragraphs that cannot be the
    answer — the batch's other proposals' old and new halves, which a
    similar-looking probe would otherwise claim as its own."""
    from .lint import closest_by_ratio

    def flat(s: str) -> str:
        return " ".join(s.split())

    # Units are paragraphs, and a paragraph is one line in this
    # pipeline's markdown — the Doc export separates them with single
    # newlines, the local file with blank lines. Splitting on newlines
    # serves both shapes.
    paras = [p for p in (flat(x) for x in re.split(r"\n+", text))
             if p and p not in exclude]
    k, _ = closest_by_ratio(probe, paras, flat, floor=0.5)
    return paras[k] if k is not None else None


def record_resolution(db: Database, manuscript_id: str, file: str,
                      forms: list[dict],
                      origin_type: str = "critique",
                      evidence_type: str = "critique_edit",
                      final_text: str | None = None,
                      threads: list[dict] | None = None) -> list[dict]:
    """Match the resolved forms back to their threads by proposal text;
    record proposal→final diffs as evidence; close the threads. Returns
    the modified-acceptance diffs (the learnings duty's feedstock).

    Origin-agnostic apart from the `staged_threads` call it makes: both
    parameters default to today's values (filter-pass design §2.2).

    `final_text` is the resolved text the forms resolved into. When given,
    a thread whose form is GONE from the marked text is not written off
    as a decline: the verdict is inferred from the text itself, because
    an author who resolved the form by hand — deleted the markers, kept
    the new prose — has accepted it (it-4c5a8038c304; author's ruling
    2026-08-31: old text still standing as-is → decline; old text gone →
    acceptance, the resolved text being the final wording). Without
    `final_text` the old behavior stands: an unmatched form is a
    decline.

    `threads` narrows the resolution to exactly the rows handed in, for
    a caller whose set is smaller than "every written thread of this
    origin on the file" (`api.resolve_revisions`: one outside caller's
    replacements, its insertions already ruled). Omitted, the set is
    read here as it always was."""
    if threads is None:
        threads = staged_threads(db, manuscript_id, file,
                                 states=("written",),
                                 origin_type=origin_type)
    diffs = []
    unmatched = list(threads)
    # Replaces match by their OLD half (verbatim, or the Doc export's
    # rendered wrapping — same as final_text_from_marked). Insertions
    # match by proposed_new first; post-edited insertions fall back FIFO
    # among the remaining insertion threads.
    for form in forms:
        match = None
        if form["kind"] == "replace":
            match = next((t for t in unmatched
                          if _same_old_half(form["old"], t["proposed_old"])),
                         None)
        elif form["kind"] == "insert":
            match = next((t for t in unmatched
                          if t["proposed_old"] == ""
                          and t["proposed_new"] == form["new"]), None)
            if match is None:
                match = next((t for t in unmatched
                              if t["proposed_old"] == ""), None)
        if match is None or match not in unmatched:
            continue
        unmatched.remove(match)
        proposed = match["proposed_new"]
        if form["new"] != proposed:
            db.update("doc_threads", match["id"],
                      {"proposed_new": form["new"], "state": "cleaned"})
            fresh = dict(db.one("SELECT * FROM doc_threads WHERE id = ?",
                                (match["id"],)))
            meta = loads(fresh.get("metadata"), {}) or {}
            meta.setdefault("original_new", proposed)
            db.update("doc_threads", match["id"],
                      {"metadata": json.dumps(meta)})
            fresh["metadata"] = json.dumps(meta)
            _edit_evidence(db, manuscript_id, fresh, "revised",
                           evidence_type=evidence_type)
            diffs.append({"file": file, "proposal": proposed,
                          "final": form["new"]})
        else:
            db.update("doc_threads", match["id"], {"state": "cleaned"})
            _edit_evidence(db, manuscript_id, match, "resolved",
                           evidence_type=evidence_type)
    norm_final = (" ".join(final_text.split())
                  if final_text is not None else None)
    claimed = {" ".join((t2[field] or "").split())
               for t2 in threads for field in ("proposed_old", "proposed_new")
               if (t2[field] or "").strip()}
    for t in unmatched:
        # The form is gone from the marked text. Without the resolved
        # text to consult, that reads as the author deleting the form
        # during the pause: a decline. WITH it, infer the verdict from
        # the prose (it-4c5a8038c304): an intact old paragraph is a
        # decline; an old paragraph that is gone was accepted — by an
        # author who resolved the form by hand instead of editing
        # inside the braces. Insertions are excluded: their old half is
        # the empty string, which is "present" in any text.
        old = " ".join((t["proposed_old"] or "").split())
        proposed = t["proposed_new"] or ""
        new = " ".join(proposed.split())
        # The old text counts as standing only OUTSIDE the landed new: a
        # new that extends its old (a sentence appended or prepended)
        # carries the old inside it once it lands, and that is the
        # acceptance, not the old text restored (SMSTTD, 2026-10-18).
        rest = (norm_final.replace(new, "\0") if new and norm_final
                else norm_final)
        if norm_final is None or not old or old in rest:
            db.update("doc_threads", t["id"], {"state": "declined"})
            _edit_evidence(db, manuscript_id, t, "declined",
                           evidence_type=evidence_type)
            continue
        if new and new in norm_final:
            db.update("doc_threads", t["id"], {"state": "cleaned"})
            _edit_evidence(db, manuscript_id, t, "resolved",
                           evidence_type=evidence_type)
            continue
        # Old gone, new not verbatim: a modified acceptance. The final
        # wording is the resolved text's closest paragraph; when nothing
        # comes close (the author folded the passage into other prose),
        # the acceptance is still recorded — their text won — with the
        # final marked unlocatable rather than guessed.
        final_para = _closest_paragraph(final_text, proposed or old,
                                        exclude=claimed)
        meta = loads(t.get("metadata"), {}) or {}
        meta.setdefault("original_new", proposed)
        if final_para is None or final_para == new:
            meta["final_unlocated"] = final_para is None
            db.update("doc_threads", t["id"],
                      {"state": "cleaned", "metadata": json.dumps(meta)})
            _edit_evidence(db, manuscript_id,
                           dict(t, metadata=json.dumps(meta)), "resolved",
                           evidence_type=evidence_type)
            continue
        db.update("doc_threads", t["id"],
                  {"state": "cleaned", "proposed_new": final_para,
                   "metadata": json.dumps(meta)})
        fresh = dict(t, proposed_new=final_para, metadata=json.dumps(meta))
        _edit_evidence(db, manuscript_id, fresh, "revised",
                       evidence_type=evidence_type)
        diffs.append({"file": file, "proposal": proposed,
                      "final": final_para})
    return diffs


LEARNINGS_THRESHOLD = 2


def settle_learnings(db: Database, manuscript: dict, diffs: list[dict],
                     config: dict) -> dict | None:
    """The second half of the margin-learnings duty: at ≥2 modified
    acceptances in ONE settle, surface a pattern candidate through the
    scoped distiller. Returns the candidate, or None — the caller owns
    its own output, which is why this lives here and not in either CLI
    path.

    Hoisted out of `cli._critique_learnings` because it was CLI-private
    and only `critique resolve` could reach it. `record_resolution` was
    origin-parameterized in the filter-pass stream, so the filter's
    proposal→final diffs have ALWAYS been recorded — but the half that
    turns them into a rule the author can ratify had never fired for a
    filter, in either transport. The Sponsor's "that path also has the
    learning loop built in" was true of the critique pass and false of
    the filter pass; doc mode did not create that gap and must not be
    the only road that closes it (design-filter-doc-settle §1.2).

    Fails soft: the distiller is best-effort and a resolve is never
    blocked by it. It runs on the GENERAL model tier, deliberately —
    the same client the critique pass uses, one code path rather than a
    second model-tier decision smuggled in under a learning-loop fix."""
    if len(diffs) < LEARNINGS_THRESHOLD:
        return None
    from . import placement
    from .llm import LLMClient

    explanations = [(d["file"], f"proposal «{d['proposal'][:120]}» became "
                                f"«{d['final'][:120]}»") for d in diffs]
    try:
        return placement.distill_batch(db, manuscript, explanations,
                                       LLMClient(config))
    except Exception:  # noqa: BLE001 — a resolve is never blocked by this
        return None
