"""Storage layer.

Every canonical persistent object derives from the KnowledgeObject base
(RFC AuthorLM §18.3): id, version, created_at, created_by, schema_version,
metadata. Historical objects (versions, transitions, intents, reviews,
evidence) are immutable; only beliefs/beliefs/graph statuses evolve, and
they evolve by bumping `version` in place while history stays in the
`evidence` and `editorial_reviews` tables (RFC Common Core §6.5).
"""

from __future__ import annotations

import getpass
import json
import sqlite3
import time
import unicodedata
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import SCHEMA_VERSION, dbperf

KNOWLEDGE_OBJECT_COLUMNS = """
    id TEXT PRIMARY KEY,
    version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    created_by TEXT NOT NULL,
    schema_version TEXT NOT NULL,
    metadata TEXT NOT NULL DEFAULT '{}'
"""

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS manuscripts (
    {KNOWLEDGE_OBJECT_COLUMNS},
    name TEXT NOT NULL UNIQUE,
    path TEXT NOT NULL,
    author TEXT NOT NULL DEFAULT '',
    copyright_owner TEXT NOT NULL DEFAULT '',
    paperback_isbn TEXT NOT NULL DEFAULT '',
    hardcover_isbn TEXT NOT NULL DEFAULT '',
    trim_width REAL NOT NULL DEFAULT 0,
    trim_height REAL NOT NULL DEFAULT 0,
    bleed INTEGER NOT NULL DEFAULT 0,
    narrator TEXT NOT NULL DEFAULT '',
    publisher TEXT NOT NULL DEFAULT '',
    copyright_year INTEGER NOT NULL DEFAULT 0,
    language TEXT NOT NULL DEFAULT ''
);

-- One collected version of a manuscript. Its text is not in this row: the
-- files it holds are its `version_files` rows, and each distinct file text
-- is kept once in `version_texts` (complete manuscript recoverable, §18.4).
-- Read and written only through revisions.py. A workspace made before the
-- version store still has a `files` JSON column here until
-- `authorlm version-store convert` moves it out (revisions.py).
CREATE TABLE IF NOT EXISTS manuscript_versions (
    {KNOWLEDGE_OBJECT_COLUMNS},
    manuscript_id TEXT NOT NULL REFERENCES manuscripts(id),
    version_no INTEGER NOT NULL,
    checksum TEXT NOT NULL,       -- revisions.checksum of the files it holds
    source TEXT NOT NULL,         -- e.g. 'snapshot'
    session_id TEXT
);

-- The files one version holds: each name it recorded (the relpath the
-- file had then, never rewritten by a rename) and the hash of its text,
-- in the order the version recorded them. The primary keys here and on
-- version_texts are safe in CREATE TABLE IF NOT EXISTS: these tables are
-- new, so no existing row can collide with them (unlike a unique index
-- added to an old table, which is never done here).
CREATE TABLE IF NOT EXISTS version_files (
    version_id TEXT NOT NULL,     -- manuscript_versions.id
    manuscript_id TEXT NOT NULL,
    position INTEGER NOT NULL,    -- order within the version, from 0
    name TEXT NOT NULL,           -- relpath as recorded then
    text_hash TEXT NOT NULL,      -- version_texts.hash
    PRIMARY KEY (version_id, name)
);

-- Every distinct file text any version holds, once: the sha256 of its
-- UTF-8 bytes, and those bytes zlib-compressed.
CREATE TABLE IF NOT EXISTS version_texts (
    hash TEXT PRIMARY KEY,
    body BLOB NOT NULL
);

-- A manuscript file's identity (docs.py). The id is the document; `relpath`
-- is the name it carries now, a display name with history. `names` is that
-- history: a JSON list of {{relpath, from, to}}, oldest first, the entry in
-- force having `to` null. At most one ACTIVE row per (manuscript, relpath),
-- kept in code (docs.ensure_documents, docs.carry_rename): a retired or
-- removed file keeps its row and its last name, so the name may be taken
-- again by another document.
CREATE TABLE IF NOT EXISTS documents (
    {KNOWLEDGE_OBJECT_COLUMNS},
    manuscript_id TEXT NOT NULL REFERENCES manuscripts(id),
    relpath TEXT NOT NULL,        -- the current name, relative to the root
    status TEXT NOT NULL DEFAULT 'active',  -- active | retired (in _retired/,
                                  -- or gone from the manuscript)
    names TEXT NOT NULL DEFAULT '[]'
);

CREATE TABLE IF NOT EXISTS illustration_prompt_versions (
    {KNOWLEDGE_OBJECT_COLUMNS},
    manuscript_id TEXT NOT NULL REFERENCES manuscripts(id),
    version_no INTEGER NOT NULL,
    checksum TEXT NOT NULL,
    files TEXT NOT NULL,          -- JSON: <slug>.md -> raw file text (_illustrations/prompts/ is
                                   -- '_'-prefixed and so invisible to manuscript_versions/collect_revision
                                   -- on purpose; this is its own recovery point, X7-3)
    source TEXT NOT NULL          -- e.g. 'pre-doc-pull', 'pre-reconcile'
);

CREATE TABLE IF NOT EXISTS editorial_transitions (
    {KNOWLEDGE_OBJECT_COLUMNS},
    manuscript_id TEXT NOT NULL,
    version_before TEXT,          -- manuscript_versions.id (NULL for the first version)
    version_after TEXT NOT NULL,
    kind TEXT NOT NULL,           -- insert | delete | rewrite | file_added | file_removed
                                  -- | file_renamed (location: the new name;
                                  -- detail: from, to, similarity)
    location TEXT NOT NULL,       -- file[#nearest-heading]
    summary TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '{{}}'
);

CREATE TABLE IF NOT EXISTS sessions (
    {KNOWLEDGE_OBJECT_COLUMNS},
    manuscript_id TEXT NOT NULL,
    started_at TEXT NOT NULL,
    ended_at TEXT,
    status TEXT NOT NULL DEFAULT 'active'   -- active | ended
);

CREATE TABLE IF NOT EXISTS declared_intents (
    {KNOWLEDGE_OBJECT_COLUMNS},
    manuscript_id TEXT NOT NULL,
    session_id TEXT,
    statement TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',  -- active | completed | abandoned
                                            -- | proposed | rejected (non-author
                                            -- sources are born proposed; a
                                            -- rejection is kept as evidence)
    outcome TEXT,
    scope TEXT,           -- file path narrowing the intent: an essay, a
                          -- part-opener (chapter-wide via the toc parent
                          -- chain), or NULL = manuscript-wide
    source_id TEXT        -- sources.id: whose judgment originated this
);

CREATE TABLE IF NOT EXISTS style_guides (
    {KNOWLEDGE_OBJECT_COLUMNS},
    manuscript_id TEXT NOT NULL,
    name TEXT NOT NULL,
    parent TEXT                             -- style_guides.id | NULL = root
);

CREATE TABLE IF NOT EXISTS style_attachments (
    {KNOWLEDGE_OBJECT_COLUMNS},
    manuscript_id TEXT NOT NULL,
    file TEXT NOT NULL,
    guide_id TEXT NOT NULL,                 -- style_guides.id
    UNIQUE (manuscript_id, file)            -- one guide per file
);

CREATE TABLE IF NOT EXISTS style_laws (
    {KNOWLEDGE_OBJECT_COLUMNS},
    manuscript_id TEXT NOT NULL,
    guide_id TEXT,        -- owning guide | NULL when file-local
    file TEXT,            -- filename for file-local overrides | NULL
    aspect TEXT NOT NULL, -- register|lexicon|syntax|structure|formatting|citation|rhetoric|figure|tone
    statement TEXT NOT NULL,
    notes TEXT,
    status TEXT NOT NULL DEFAULT 'active',  -- active | retired | proposed
                                            -- | rejected (critique intake)
    overrides TEXT,       -- style_laws.id displaced by this element
    source_id TEXT,
    CHECK ((guide_id IS NULL) != (file IS NULL))
);

CREATE TABLE IF NOT EXISTS inferred_intents (
    {KNOWLEDGE_OBJECT_COLUMNS},
    manuscript_id TEXT NOT NULL,
    statement TEXT NOT NULL,
    confidence REAL NOT NULL DEFAULT 0.3,
    status TEXT NOT NULL DEFAULT 'hypothesis',  -- hypothesis | confirmed | retired
    evidence TEXT NOT NULL DEFAULT '[]'
);

CREATE TABLE IF NOT EXISTS editorial_episodes (
    {KNOWLEDGE_OBJECT_COLUMNS},
    manuscript_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    intent_id TEXT,               -- declared_intents.id
    transition_ids TEXT NOT NULL DEFAULT '[]',
    outcome TEXT,
    status TEXT NOT NULL DEFAULT 'open'     -- open | closed
);

CREATE TABLE IF NOT EXISTS concept_nodes (
    {KNOWLEDGE_OBJECT_COLUMNS},
    manuscript_id TEXT NOT NULL,
    name TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'concept',   -- concept | objection | example | metaphor | question | historical_reference | mathematical_construct | syllogism
    status TEXT NOT NULL DEFAULT 'declared',-- declared | realized
    introduced_in TEXT,
    notes TEXT,
    aliases TEXT NOT NULL DEFAULT '[]',     -- JSON list of alternate names
    source_id TEXT
);

CREATE TABLE IF NOT EXISTS concept_edges (
    {KNOWLEDGE_OBJECT_COLUMNS},
    manuscript_id TEXT NOT NULL,
    from_node TEXT NOT NULL,      -- concept_nodes.id
    relation TEXT NOT NULL,       -- depends_on | motivates | contrasts_with | elaborates | generalizes | specializes | answers | foreshadows | illustrates | permits | creates | distinguishes | defines | leads_to | refutes | co_occurs
    to_node TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'declared',-- declared | inferred | realized
    support INTEGER NOT NULL DEFAULT 0,     -- len(evidence): the extraction runs that grounded it
    evidence TEXT NOT NULL DEFAULT '[]',    -- JSON list of grounding spans, one per run that
                                  -- (re-)found the edge: [{{run, file, section, paragraph,
                                  -- span}}] (docs/extraction-redesign.md §4.8); metadata
                                  -- adds extraction: {{score, adjudicator, reason}}
    source_id TEXT
);

CREATE TABLE IF NOT EXISTS editorial_beliefs (
    {KNOWLEDGE_OBJECT_COLUMNS},
    manuscript_id TEXT NOT NULL,
    statement TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'candidate',  -- candidate | validated | retired
    confidence REAL NOT NULL DEFAULT 0.3,
    supporting INTEGER NOT NULL DEFAULT 0,
    contradicting INTEGER NOT NULL DEFAULT 0,
    outstanding_questions TEXT NOT NULL DEFAULT '[]',
    source TEXT NOT NULL DEFAULT 'review-explanation',
    source_id TEXT
);

CREATE TABLE IF NOT EXISTS guidance_history (
    {KNOWLEDGE_OBJECT_COLUMNS},
    manuscript_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    intent_id TEXT,
    batch_id TEXT NOT NULL,
    batch_index INTEGER NOT NULL,           -- 0 for abstention record
    kind TEXT NOT NULL,                     -- bridge | prerequisite | definition | belief_reminder | focus | abstention
    suggestion TEXT NOT NULL,
    explanation TEXT NOT NULL,              -- why: evidence this traces to (§11.6)
    state TEXT NOT NULL DEFAULT 'proposed'  -- proposed | accepted | rejected | modified | deferred | superseded
);

CREATE TABLE IF NOT EXISTS editorial_reviews (
    {KNOWLEDGE_OBJECT_COLUMNS},
    manuscript_id TEXT NOT NULL,
    guidance_id TEXT NOT NULL,
    decision TEXT NOT NULL,                 -- accepted | rejected | modified | deferred
    explanation TEXT
);

CREATE TABLE IF NOT EXISTS knowledge_proposals (
    {KNOWLEDGE_OBJECT_COLUMNS},
    manuscript_id TEXT NOT NULL,
    kind TEXT NOT NULL,           -- note_update | revival | edge_reproposal | belief_revival
    target TEXT NOT NULL,         -- id of the resolved object the proposal is against
    payload TEXT NOT NULL,        -- JSON: current vs proposed
    content_hash TEXT NOT NULL,   -- dedupe: a dismissed proposal never returns verbatim
    source TEXT NOT NULL DEFAULT 'extraction',  -- 'extraction/<run>' from the redesigned
                                  -- pipeline, so one run's proposals list together
    state TEXT NOT NULL DEFAULT 'open'      -- open | adopted | dismissed | demoted |
                                  -- superseded (machine clean-up, not an author
                                  -- verdict: neither the identical-content check
                                  -- nor the firewall reads it, so a superseded
                                  -- question may be raised again; §4.8)
);

CREATE TABLE IF NOT EXISTS evidence (
    {KNOWLEDGE_OBJECT_COLUMNS},
    manuscript_id TEXT NOT NULL,
    episode_id TEXT,
    evidence_type TEXT NOT NULL,            -- author_review | briefing_answer | observation
    signal TEXT NOT NULL,                   -- accepted | rejected | modified | deferred | declared
    target TEXT NOT NULL,
    supports_belief TEXT,                   -- editorial_beliefs.id
    weight TEXT NOT NULL DEFAULT 'medium',
    source_id TEXT
);

CREATE TABLE IF NOT EXISTS doc_comments (
    {KNOWLEDGE_OBJECT_COLUMNS},
    manuscript_id TEXT NOT NULL,
    comment_id TEXT NOT NULL,     -- Drive comment id (dedupe + resolve handle)
    file TEXT,                    -- relpath; NULL when the quote match is ambiguous
    location TEXT,                -- file#nearest-heading (transition convention)
    quoted TEXT,                  -- the anchor text the comment was attached to
    content TEXT NOT NULL,        -- the author's words, verbatim
    author TEXT,
    comment_created TEXT,         -- Doc-side timestamp
    replies TEXT NOT NULL DEFAULT '[]',
    state TEXT NOT NULL DEFAULT 'ingested', -- ingested | resolved
    UNIQUE (manuscript_id, comment_id)
);

CREATE TABLE IF NOT EXISTS doc_threads (
    {KNOWLEDGE_OBJECT_COLUMNS},
    manuscript_id TEXT NOT NULL,
    origin_type TEXT NOT NULL,    -- author_comment | critique | filter  (and
                                  -- `lens` when a lens finding starts carrying
                                  -- a proposal — filter-pass design §2.4's
                                  -- deferred contract). The PRODUCER at the
                                  -- finding→edit door (§2.1).
    origin_id TEXT NOT NULL,      -- Drive comment id | owner:file:ordinal
                                  -- (pass or filter run id + ordinal); the
                                  -- thread's join key
    file TEXT NOT NULL,           -- relpath of the tab the thread lives in
    anchor_quote TEXT,            -- the span the author's comment anchors
    proposed_old TEXT,            -- exact text to be replaced (verbatim law);
                                  -- '' for a {{new}}-only insertion
    proposed_new TEXT,            -- exact replacement
    note TEXT,                    -- short body of our prefixed proposal reply /
                                  -- the editor's one-line why
    state TEXT NOT NULL DEFAULT 'proposed',
        -- proposed | conversation | applied | cleaned | declined |
        -- withdrawn | stale
        -- critique threads add: accepted | rejected | written
    our_reply_ids TEXT NOT NULL DEFAULT '[]',   -- JSON: replies we posted
    last_author_reply_id TEXT,    -- idempotency watermark for verdicts
    scope_kind TEXT,              -- file | guide | manuscript (evidence step)
    scope_ref TEXT,               -- relpath, sg-*, or ms-* (ids where they exist)
    UNIQUE (manuscript_id, origin_type, origin_id)
);

-- The developmental edit's record (devedit.py): one row per item of a run,
-- the current view. `body` holds the item as proposed (JSON: original,
-- proposed, move, tier, why, reason, finding, check, ...); the state the
-- author's verdicts change lives in its own columns, so each verdict is one
-- row update in one transaction and two writers never overwrite each other.
CREATE TABLE IF NOT EXISTS devedit_items (
    {KNOWLEDGE_OBJECT_COLUMNS},
    manuscript_id TEXT NOT NULL,
    run TEXT NOT NULL,            -- the run folder's name, _devedit/<run>
    item_id TEXT NOT NULL,        -- the item id within the run
    file TEXT NOT NULL,           -- relpath the item edits
    ord INTEGER NOT NULL DEFAULT 0,  -- review order (reading order, position)
    gathered INTEGER NOT NULL DEFAULT 0, -- 1: gathered from the findings
    queued INTEGER NOT NULL DEFAULT 0,   -- 1: in the review queue
    body TEXT NOT NULL DEFAULT '{{}}',
    verdict TEXT,                 -- accept | reject | defer
    final TEXT,                   -- the text the verdict settled on
    reason_given TEXT,
    author_text TEXT,             -- the author's own wording on a reject/defer
    revised INTEGER NOT NULL DEFAULT 0,
    decided TEXT,                 -- when the last verdict landed
    applied TEXT,                 -- when the file took the change (NULL: not)
    reverted TEXT,                -- when an applied change was undone
    pushed TEXT,                  -- when the file reached the Doc since
    UNIQUE (manuscript_id, run, item_id)
);

-- Append-only history beside an item table: one row per verdict, apply,
-- undo or push, with its time and actor. `source` names the record the
-- item belongs to ('devedit'; Merge forms may write here in the same shape).
CREATE TABLE IF NOT EXISTS edit_events (
    {KNOWLEDGE_OBJECT_COLUMNS},
    manuscript_id TEXT NOT NULL,
    source TEXT NOT NULL,         -- devedit
    run TEXT NOT NULL DEFAULT '',
    item_id TEXT NOT NULL,
    file TEXT NOT NULL DEFAULT '',
    event TEXT NOT NULL,          -- verdict | revise | apply | undo | push | import
    verdict TEXT,
    detail TEXT NOT NULL DEFAULT '{{}}',  -- JSON: final, reason, author_text, ...
    at TEXT NOT NULL,
    actor TEXT NOT NULL DEFAULT ''        -- page | chat | authorlm | import
);

CREATE TABLE IF NOT EXISTS illus_proposals (
    {KNOWLEDGE_OBJECT_COLUMNS},
    manuscript_id TEXT NOT NULL,
    file TEXT NOT NULL,           -- relpath the placement targets
    anchor TEXT NOT NULL,         -- verbatim paragraph tail the tag follows
    description TEXT NOT NULL,    -- proposed [Illustration: …] description
    criterion TEXT,               -- which ratified placement criterion
    rationale TEXT,               -- the spot-finder's one-line why
    revises TEXT,                 -- existing tag prompt when this is a
                                  -- revision, else NULL (new placement)
    state TEXT NOT NULL DEFAULT 'proposed'
        -- proposed | accepted | rejected | stale
);

CREATE TABLE IF NOT EXISTS writeups (
    {KNOWLEDGE_OBJECT_COLUMNS},
    manuscript_id TEXT NOT NULL,
    intent_id TEXT NOT NULL,      -- declared_intents.id; N writeups per intent
    file TEXT NOT NULL,           -- relpath; exactly one file per writeup
    mode TEXT NOT NULL DEFAULT 'fresh',     -- fresh (revision mode not built)
    status TEXT NOT NULL DEFAULT 'active',  -- active | completed | abandoned
    source_version_id TEXT,       -- manuscript_versions.id pinned at start;
                                  -- raw material for drafting, restore target
                                  -- for abandon
    plan TEXT NOT NULL DEFAULT '[]',        -- JSON: ordered beat specs, each
                                  -- carrying a stable monotonic n (never
                                  -- reused across replans)
    cursor INTEGER NOT NULL DEFAULT 0,      -- index into plan of the current beat
    learnings TEXT NOT NULL DEFAULT '[]'    -- JSON: distilled session lessons
);

CREATE TABLE IF NOT EXISTS improvement_tasks (
    {KNOWLEDGE_OBJECT_COLUMNS},
    manuscript_id TEXT,           -- provenance only; NULL = tool-global defect
    session_id TEXT,              -- authoring session where the defect was confirmed
    title TEXT NOT NULL,
    evidence TEXT NOT NULL,       -- what happened, with file:line specifics
    given TEXT NOT NULL,          -- repro: input/state
    observed TEXT NOT NULL,       -- repro: wrong behavior
    expected TEXT NOT NULL,       -- repro: author's verdict, verbatim where possible
    status TEXT NOT NULL DEFAULT 'open',    -- open | in_progress | proposed | resolved | dismissed
    resolution TEXT               -- fix summary + encoded test, or dismissal reason
);

CREATE TABLE IF NOT EXISTS sources (
    {KNOWLEDGE_OBJECT_COLUMNS},
    kind TEXT NOT NULL,           -- author | critic | system
    name TEXT NOT NULL,           -- "nagarkar", "SMSTTD Editorial Analysis", "authorlm"
    detail TEXT,                  -- e.g. "literary critic, docx, 2026-08-13"
    UNIQUE (kind, name)
);

CREATE TABLE IF NOT EXISTS essay_summaries (
    {KNOWLEDGE_OBJECT_COLUMNS},
    manuscript_id TEXT NOT NULL,
    file TEXT NOT NULL,           -- toc [[chapter]] entry
    summary TEXT NOT NULL,        -- the editor's working memory of this essay
    source_hash TEXT NOT NULL,    -- hash of the essay text summarized; a
                                  -- mismatch is a lie about the text and
                                  -- blocks the edit pass
    upstream_hash TEXT NOT NULL,  -- hash of the prior summaries this one was
                                  -- conditioned on
    upstream_stale INTEGER NOT NULL DEFAULT 0,  -- tolerated by the edit pass;
                                  -- cleared by rebuild (mark, don't cascade)
    status TEXT NOT NULL DEFAULT 'current',  -- current | deprecated (the
                                  -- file left the toc — never deleted, the
                                  -- record of an essay that existed; excluded
                                  -- from stale counts and the edit pass's
                                  -- prerequisites, both of which are driven
                                  -- off the current toc reading order)
    sections_hash TEXT NOT NULL DEFAULT '',  -- hash of the ordered section
                                  -- hashes at build (summary-hierarchy
                                  -- design §4.3): tells "my sections
                                  -- changed" from "the text changed under
                                  -- me"; '' only on a pre-hierarchy row,
                                  -- replaced by the first full rebuild
    model TEXT NOT NULL DEFAULT '',  -- which model wrote it (the ledger's key)
    UNIQUE (manuscript_id, file)
);

-- Summary hierarchy (docs/summary-hierarchy-design.md §4). Three tables,
-- one fact each (§9): the levels differ in key, in what `status` means
-- and in which carries `upstream_stale`. Freshness (missing / stale) is
-- DERIVED at read time from the hashes (summaries.level_status); the only
-- stored flags are `status` (current | orphaned: the row's text is no
-- longer in the file, kept for the learning loop, pruned by a verb) and
-- the essay row's `upstream_stale`.

CREATE TABLE IF NOT EXISTS paragraph_summaries (
    {KNOWLEDGE_OBJECT_COLUMNS},
    manuscript_id TEXT NOT NULL,
    file TEXT NOT NULL,
    para_hash TEXT NOT NULL,      -- hash of the paragraph's normalized text:
                                  -- the identity (§4.1); a moved paragraph
                                  -- keeps its row, an edited one gets a new
                                  -- row and orphans the old
    ordinal INTEGER NOT NULL,     -- 1-based position at last build (display)
    section_ordinal INTEGER NOT NULL,  -- the section it sat in at last build
    kind TEXT NOT NULL,           -- heading | verse | dialogue | prose
    record TEXT NOT NULL,         -- the JSON object of §3.2 (empty for a heading)
    model TEXT NOT NULL,          -- which model wrote it ('' for a heading)
    status TEXT NOT NULL DEFAULT 'current',  -- current | orphaned
    UNIQUE (manuscript_id, file, para_hash)
);

CREATE TABLE IF NOT EXISTS section_summaries (
    {KNOWLEDGE_OBJECT_COLUMNS},
    manuscript_id TEXT NOT NULL,
    file TEXT NOT NULL,
    section_hash TEXT NOT NULL,   -- hash of the ordered para_hashes (§4.2)
    section_ordinal INTEGER NOT NULL,  -- position at last build
    heading TEXT,                 -- the heading line, NULL for a preamble
    para_hashes TEXT NOT NULL,    -- JSON list, in order (a refrain appears twice)
    summary TEXT NOT NULL,        -- POINT / MOVES / DEPENDS ON / LEAVES OPEN
    model TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'current',  -- current | orphaned
    UNIQUE (manuscript_id, file, section_hash)
);

CREATE TABLE IF NOT EXISTS critique_passes (
    {KNOWLEDGE_OBJECT_COLUMNS},
    manuscript_id TEXT NOT NULL,
    source_id TEXT NOT NULL,      -- sources.id of the critique being processed
    cursor INTEGER NOT NULL DEFAULT 0,      -- index into toc reading order
    essay_state TEXT NOT NULL DEFAULT '{{}}',   -- JSON: file -> pending |
                                  -- proposed | triaged | written | resolved | skipped
    pinned_versions TEXT NOT NULL DEFAULT '{{}}',  -- JSON: file ->
                                  -- manuscript_versions.id (pre-pass pin, set
                                  -- at diff-write; rollback target)
    status TEXT NOT NULL DEFAULT 'active'   -- active | completed | abandoned
);

-- One application of one FILTER to one file (filter-pass design §1.7).
-- A filter run is not bound to a writeup, an intent, a critique pass or a
-- session, so it has no host row to hang metadata off: it gets its own
-- table rather than corrupting critique_passes' state machine. No index
-- (§15.17's discipline); dbperf is the trigger if the tables ever grow.
CREATE TABLE IF NOT EXISTS filter_runs (
    {KNOWLEDGE_OBJECT_COLUMNS},
    manuscript_id       TEXT NOT NULL,
    filter              TEXT NOT NULL,   -- the artifact's name (_filters/<name>.md)
    class               TEXT NOT NULL,   -- sequential | global, FROZEN at run start
    file                TEXT NOT NULL,   -- relpath; exactly one file per run
    source_version_id   TEXT,            -- manuscript_versions.id pinned at start:
                                         -- the text the units were read from, and
                                         -- the rollback target
    unit_count          INTEGER NOT NULL DEFAULT 0,   -- units at pin time
    cursor              INTEGER NOT NULL DEFAULT 0,   -- units recorded so far
    state               TEXT,            -- opaque carried text (sequential)
    registry            TEXT,            -- opaque frozen text (global prelude)
    result_version_id   TEXT,            -- manuscript_versions.id produced at resolve
    status              TEXT NOT NULL DEFAULT 'active'
                                         -- active | settled | abandoned
);

-- One asked-for run of a filter or a lens on one chapter file, written by
-- the Filters and lenses page (runs_page.py) for a session to carry out
-- (`authorlm requests`). The row holds only the ask: what the run has done
-- is read from filter_runs, doc_threads and the lens findings each time,
-- never stored here. Rows are never deleted; one taken off the list is
-- `cancelled`.
CREATE TABLE IF NOT EXISTS run_requests (
    {KNOWLEDGE_OBJECT_COLUMNS},
    manuscript_id   TEXT NOT NULL,
    kind            TEXT NOT NULL,   -- filter | lens
    name            TEXT NOT NULL,   -- the artifact's name
    file            TEXT NOT NULL,   -- relpath; one file per request
    status          TEXT NOT NULL DEFAULT 'queued',  -- queued | cancelled
    cancelled_at    TEXT
);

-- One paragraph a fix on the Filters page's Lint view changed
-- (lint_page.py): the text before and after, for the author to read and
-- undo. A fix goes straight into the file and its tab, never a form; this
-- is its record. `undone_at` is set when Undo put the before back (the
-- undo is logged as its own rows). `restaged` holds the forms withdrawn
-- and restaged to carry the fix, as staged again (JSON), or NULL.
CREATE TABLE IF NOT EXISTS lint_changes (
    {KNOWLEDGE_OBJECT_COLUMNS},
    manuscript_id   TEXT NOT NULL,
    batch_id        TEXT NOT NULL,   -- one Apply click
    file            TEXT NOT NULL,   -- relpath
    rule            TEXT NOT NULL,   -- the lint rule(s) fixed, or 'undo'
    line            INTEGER,         -- the paragraph's first line, before
    before_text     TEXT NOT NULL,
    after_text      TEXT NOT NULL,
    pushed          INTEGER NOT NULL DEFAULT 0,  -- 1: the tab got it too
    undone_at       TEXT,
    restaged        TEXT
);

-- One shared whole-essay reading per (filter family, file), issue #412
-- (readings.py). A run COPIES it into filter_runs.registry at prelude time
-- and never reads it again, so a later reading cannot touch a live run.
-- Rows are superseded, never edited: at most one 'current' per key.
CREATE TABLE IF NOT EXISTS filter_readings (
    {KNOWLEDGE_OBJECT_COLUMNS},
    manuscript_id   TEXT NOT NULL,
    reading         TEXT NOT NULL,   -- the group, from front matter `reading`
    file            TEXT NOT NULL,   -- relpath
    registry        TEXT NOT NULL,   -- the reading
    run_id          TEXT,            -- the filter run whose prelude made it
    status          TEXT NOT NULL DEFAULT 'current',  -- current | superseded
    superseded_at   TEXT
);

CREATE TABLE IF NOT EXISTS triage_runs (
    {KNOWLEDGE_OBJECT_COLUMNS},
    manuscript_id TEXT NOT NULL,
    triage_type TEXT NOT NULL,              -- concepts | edges
    profile_id TEXT NOT NULL,
    profile_version TEXT NOT NULL,
    profile_snapshot TEXT NOT NULL,
    manuscript_version_id TEXT NOT NULL,
    requested_ids TEXT NOT NULL DEFAULT '[]',
    context TEXT NOT NULL DEFAULT '{{}}',
    status TEXT NOT NULL DEFAULT 'incomplete', -- incomplete | complete
    completed_at TEXT
);

CREATE TABLE IF NOT EXISTS triage_assessments (
    {KNOWLEDGE_OBJECT_COLUMNS},
    manuscript_id TEXT NOT NULL,
    run_id TEXT NOT NULL REFERENCES triage_runs(id),
    triage_type TEXT NOT NULL,
    object_id TEXT NOT NULL,
    object_version INTEGER NOT NULL,
    output TEXT NOT NULL,
    UNIQUE (run_id, object_id)
);

CREATE TABLE IF NOT EXISTS triage_drafts (
    {KNOWLEDGE_OBJECT_COLUMNS},
    manuscript_id TEXT NOT NULL,
    triage_type TEXT NOT NULL,
    object_id TEXT NOT NULL,
    object_version INTEGER NOT NULL,
    action TEXT NOT NULL,
    parameters TEXT NOT NULL DEFAULT '{{}}',
    reason TEXT,
    updated_at TEXT NOT NULL,
    UNIQUE (manuscript_id, triage_type, object_id)
);

-- The register of settled choices (register.py): one row per choice, with
-- the author's words verbatim and the machine's reading of them side by
-- side. A settled row's words and reading never change in place: a change
-- is a new row whose `supersedes` names the old one. A key is unique among
-- the live rows (proposed, settled, reopened) of its kind in a manuscript,
-- kept in code (register.add).
CREATE TABLE IF NOT EXISTS register_entries (
    {KNOWLEDGE_OBJECT_COLUMNS},
    manuscript_id TEXT NOT NULL,
    kind TEXT NOT NULL,           -- one of register.KINDS
    key TEXT NOT NULL,            -- a short slug
    author_words TEXT NOT NULL DEFAULT '',  -- verbatim, never paraphrased
    reading TEXT NOT NULL DEFAULT '',       -- the machine's reading of them
    test TEXT,                    -- the entry as a check a chapter meets or fails
    status TEXT NOT NULL DEFAULT 'proposed',  -- proposed | settled |
                                  -- reopened | superseded
    scope_document_id TEXT,       -- NULL: the whole book; else a dc- id
    supersedes TEXT,              -- the entry this one replaced
    settled_at TEXT,              -- when it was last settled
    note TEXT                     -- why it was reopened or revised
);

-- Work that rests on a register entry (register.use): which entry, who did
-- the work, and whether the work applies the entry as written or infers
-- something the entry does not say.
CREATE TABLE IF NOT EXISTS register_uses (
    {KNOWLEDGE_OBJECT_COLUMNS},
    manuscript_id TEXT NOT NULL,
    entry_id TEXT NOT NULL,       -- register_entries.id
    step_run_id TEXT,             -- step_runs.id, when a workflow step did it
    document_id TEXT,             -- the dc- id of the chapter the work is in
    actor TEXT NOT NULL,
    mode TEXT NOT NULL,           -- applies | infers
    note TEXT NOT NULL DEFAULT ''
);

-- One attempt at one step of a book's workflow for one scope (book.py).
-- The scope is the whole book, a part (the dc- id of the part's opening
-- document; NULL when the book has no parts and is read as one) or a
-- chapter (its dc- id). Nothing here is deleted: a restart marks runs
-- superseded and the next attempt is a new row.
CREATE TABLE IF NOT EXISTS step_runs (
    {KNOWLEDGE_OBJECT_COLUMNS},
    manuscript_id TEXT NOT NULL,
    step TEXT NOT NULL,           -- the step id in the book's definition
    scope_kind TEXT NOT NULL,     -- book | part | chapter
    scope_document_id TEXT,       -- NULL for the book, else a dc- id
    attempt INTEGER NOT NULL,     -- 1, 2, ... per step and scope
    status TEXT NOT NULL,         -- running | waiting | done | failed |
                                  -- superseded; changed only by
                                  -- book._transition, which logs the change
    actor TEXT NOT NULL,          -- copied from the definition at start
    note TEXT NOT NULL DEFAULT '',
    result TEXT NOT NULL DEFAULT '{{}}',  -- JSON: what the role handed back
    finished_at TEXT,
    superseded_by TEXT,           -- the next attempt's run id, once started
    superseded_reason TEXT,       -- the reason given to `book restart`
    failed_reason TEXT,           -- the reason given to `book fail`
    definition_hash TEXT NOT NULL,  -- the definition file when it started
    contract_hash TEXT NOT NULL   -- this step's contract when it started
);

-- The append-only log of a book workflow (book.py): one row per change of
-- a step run's status, written in the same transaction as the change, and
-- one row per thing recorded under a run that leaves its status as it is
-- (a landing, a first draft, a change put back: from_status = to_status).
-- Rows are never updated or deleted.
CREATE TABLE IF NOT EXISTS step_events (
    {KNOWLEDGE_OBJECT_COLUMNS},
    manuscript_id TEXT NOT NULL,
    run_id TEXT NOT NULL,         -- step_runs.id
    step TEXT NOT NULL,
    scope_kind TEXT NOT NULL,     -- book | part | chapter
    scope_document_id TEXT,       -- NULL for the book, else a dc- id
    from_status TEXT,             -- NULL: the run was started
    to_status TEXT NOT NULL,
    actor TEXT NOT NULL,          -- the run's actor, or `restart`
    reason TEXT NOT NULL DEFAULT ''
);

-- One change an agent role landed in a chapter file under a step run
-- (changes.py), for a manuscript whose `agent_edits` setting is direct.
-- Keyed by document id, so a renamed chapter keeps its change list. A
-- change put back keeps its row: status becomes reverted, with who and
-- why. Rows are never deleted.
CREATE TABLE IF NOT EXISTS step_changes (
    {KNOWLEDGE_OBJECT_COLUMNS},
    manuscript_id TEXT NOT NULL,
    run_id TEXT NOT NULL,         -- step_runs.id
    step TEXT NOT NULL,           -- the step id, copied from the run
    role TEXT NOT NULL,           -- the step's role when the change landed
    document_id TEXT NOT NULL,    -- the dc- id of the chapter file
    seq INTEGER NOT NULL,         -- 1, 2, ... per run, in the order landed
    old TEXT NOT NULL,            -- the words that stood, verbatim
    new TEXT NOT NULL,            -- the words that replaced them
    note TEXT NOT NULL,           -- why, and by what law, entry or filter
    status TEXT NOT NULL DEFAULT 'applied',  -- applied | reverted
    reverted_at TEXT,
    reverted_by TEXT,             -- who put it back
    reverted_reason TEXT          -- their reason, verbatim
);

-- The per-essay editing workflow (workflow/, design
-- docs/plans/filter-lens-consolidation.md §11.9, §12 row 1). A workflow is
-- one essay and one kind; each run of it is an instance; the instance's
-- turns are the editing session, the continuity every engine is fed from
-- (§11.9 Q5). The author's choices are decisions; a decision is a ruling
-- only when the author marks it so (Q14).
CREATE TABLE IF NOT EXISTS workflows (
    {KNOWLEDGE_OBJECT_COLUMNS},
    manuscript_id TEXT NOT NULL,
    file TEXT NOT NULL,           -- the essay's relpath
    kind TEXT NOT NULL,           -- new | refine | re-review
    UNIQUE (manuscript_id, file, kind)
);

CREATE TABLE IF NOT EXISTS workflow_instances (
    {KNOWLEDGE_OBJECT_COLUMNS},
    workflow_id TEXT NOT NULL,    -- workflows.id
    manuscript_id TEXT NOT NULL,
    file TEXT NOT NULL,           -- copied from the workflow, for lookups
    kind TEXT NOT NULL,           -- copied from the workflow
    number INTEGER NOT NULL,      -- 1, 2, ... per workflow
    step TEXT NOT NULL DEFAULT 'start',  -- start | letter | construction |
                                  -- wrapup | filters | lint | done
    brief TEXT NOT NULL DEFAULT '',      -- what the author wants this time
    reference TEXT NOT NULL DEFAULT '[]',  -- JSON: essay files, whole text,
                                  -- content binding, never imitated
    voice TEXT NOT NULL DEFAULT '[]',      -- JSON: essay files, whole text, style
    aware TEXT NOT NULL DEFAULT '[]',      -- JSON: essay files, summaries only
    sources TEXT NOT NULL DEFAULT '[]',    -- JSON: draft files the engine reads whole (core.SOURCES_DIR)
    edit TEXT NOT NULL DEFAULT '[]',       -- JSON: essay files, whole text, that
                                  -- this workflow may change (the wrap-up's
                                  -- `elsewhere` items)
    engine TEXT NOT NULL,         -- claude-headless | openai-api | ...
    model TEXT NOT NULL DEFAULT '',
    engine_state TEXT NOT NULL DEFAULT '{{}}',  -- JSON the engine keeps
                                  -- (e.g. a headless session id)
    unit TEXT NOT NULL,           -- construction: paragraph | section
    construction_mode TEXT NOT NULL,  -- beats | apply-findings
    filter_unit TEXT NOT NULL DEFAULT 'section',  -- paragraph | section
    filters TEXT NOT NULL DEFAULT '[]',    -- JSON: the passes selected
    filters_confirmed INTEGER NOT NULL DEFAULT 0,  -- 1: the author set them
                                  -- this instance (0: carried over, pre-ticked)
    carried_from TEXT,            -- the instance the choices came from
    toc_order TEXT NOT NULL DEFAULT '[]',  -- JSON: reading order at start
    base_text TEXT,               -- the essay as construction found it: every
                                  -- walk is cut from this, not the live file
                                  -- (NULL: not yet taken; the file is read)
    updated_at TEXT NOT NULL,
    finished_at TEXT,
    UNIQUE (workflow_id, number)
);

-- One row per turn of an instance's session, append-only.
CREATE TABLE IF NOT EXISTS session_turns (
    {KNOWLEDGE_OBJECT_COLUMNS},
    instance_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    step TEXT NOT NULL,           -- the instance's step when the turn ran
    unit_label TEXT NOT NULL DEFAULT '',  -- e.g. "paragraph 7", "section 2"
    action TEXT NOT NULL,         -- accept | reject | redo | edit | reply | start
    author_text TEXT NOT NULL DEFAULT '',
    blurbs TEXT NOT NULL DEFAULT '[]',     -- JSON: blurbs ticked
    reply TEXT NOT NULL DEFAULT '',        -- the model's reply text
    reason TEXT NOT NULL DEFAULT '',       -- what changed and why
    proposed TEXT NOT NULL DEFAULT '',     -- the proposed text (the form)
    engine TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    usage TEXT NOT NULL DEFAULT '{{}}',    -- JSON: input, cached, output,
                                  -- dollars, est_subscription
    requests TEXT NOT NULL DEFAULT '[]',   -- JSON: [{{name, args, chars}}]
    unit_before TEXT NOT NULL DEFAULT '',  -- the unit's original text when
                                  -- the turn ran: what a ruling lands on
    edits TEXT NOT NULL DEFAULT '{{}}',    -- JSON: {{changes: [...], placement}}
                                  -- (workflow/edits.py); {{}}: none
    UNIQUE (instance_id, seq)
);

-- Landing (workflow/landing.py): the ruled units written into the essay
-- file and pushed to its Doc tab. One row per landing run, with the file
-- before and after it, so a landing can be undone; one row per ruled unit,
-- keyed by the ruling turn, so landing twice lands nothing twice.
CREATE TABLE IF NOT EXISTS workflow_land_runs (
    {KNOWLEDGE_OBJECT_COLUMNS},
    instance_id TEXT NOT NULL,
    file TEXT NOT NULL,
    trigger TEXT NOT NULL DEFAULT '',     -- step-end | verb | page | reopen
    pre_text TEXT,                -- the file before (NULL: it did not exist)
    post_text TEXT,               -- the file after (NULL: nothing written)
    landed INTEGER NOT NULL DEFAULT 0,    -- units written this run
    pushed INTEGER NOT NULL DEFAULT 0,    -- 1: the Doc tab was brought up
    note TEXT NOT NULL DEFAULT '',        -- why nothing was written or pushed
    actor TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS workflow_landings (
    {KNOWLEDGE_OBJECT_COLUMNS},
    instance_id TEXT NOT NULL,
    step TEXT NOT NULL,           -- construction | wrapup | filters
    stretch INTEGER NOT NULL DEFAULT 1,  -- the walk's stretch (unit switches)
    label TEXT NOT NULL,          -- the unit's label in that stretch
    seq INTEGER NOT NULL,         -- the ruling turn's seq
    state TEXT NOT NULL,          -- landed | needs-owner | reverted | left
    original TEXT NOT NULL DEFAULT '',
    new TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    run_id TEXT,                  -- workflow_land_runs.id that last moved it
    updated_at TEXT NOT NULL,
    UNIQUE (instance_id, step, stretch, label, seq)
);

-- law_id: the style law a principle or ruling was promoted to
-- (workflow/promote.py), NULL until then.
CREATE TABLE IF NOT EXISTS workflow_decisions (
    {KNOWLEDGE_OBJECT_COLUMNS},
    instance_id TEXT NOT NULL,
    kind TEXT NOT NULL,           -- skip | engine-switch | unit-switch |
                                  -- list-change | brief-change |
                                  -- principle | ruling
    reason TEXT NOT NULL DEFAULT '',
    words TEXT NOT NULL DEFAULT '',        -- the author's words, verbatim
    detail TEXT NOT NULL DEFAULT '{{}}',   -- JSON: from, to, list, essay, ...
    law_id TEXT REFERENCES style_laws(id)
);

-- A model turn the Workflows page runs in the background (workflow/jobs.py):
-- one row per attempt. A failed attempt stays, with its error, so the page
-- can show it with Retry; a turn that succeeded is on session_turns.
CREATE TABLE IF NOT EXISTS workflow_jobs (
    {KNOWLEDGE_OBJECT_COLUMNS},
    instance_id TEXT NOT NULL,
    method TEXT NOT NULL,         -- the page method: recommend, letter, ...
    params TEXT NOT NULL DEFAULT '{{}}',   -- JSON: what Retry sends again
    state TEXT NOT NULL,          -- running | done | failed | dismissed;
                                  -- a draft ahead also adopted | discarded
    error TEXT NOT NULL DEFAULT '',
    progress TEXT NOT NULL DEFAULT '{{}}', -- JSON: requests so far, last, ...
    owner TEXT NOT NULL DEFAULT '',        -- "<pid>:<token>" of the server
                                  -- process running it
    started_at TEXT NOT NULL,
    finished_at TEXT,
    result TEXT NOT NULL DEFAULT '{{}}'    -- JSON: a draft ahead's reply and
                                  -- what it was drafted on (jobs.AHEAD)
);
CREATE INDEX IF NOT EXISTS idx_workflow_jobs_instance
    ON workflow_jobs (instance_id, started_at);

-- A comment or question the author wrote on one paragraph of the audiobook
-- page, and the agent's answer to it (para_comments.py). One row per
-- comment; a follow-up is a row of the same thread. The row is also the
-- attempt: `running` while the agent's turn runs, then `done`, or `failed`
-- with the error (Retry runs the same row again).
CREATE TABLE IF NOT EXISTS paragraph_comments (
    {KNOWLEDGE_OBJECT_COLUMNS},
    manuscript_id TEXT NOT NULL,
    file TEXT NOT NULL,           -- the chapter's file
    stem TEXT NOT NULL,           -- the chapter on the audiobook page
    thread_id TEXT NOT NULL,      -- the id of the thread's first comment
    section_id TEXT NOT NULL,     -- the paragraph's id; the thread's rows
                                  -- move together when it is found again
    paragraph_text TEXT NOT NULL, -- the paragraph as spoken, for when the
                                  -- id no longer matches
    comment TEXT NOT NULL,        -- the author's words, verbatim
    state TEXT NOT NULL,          -- running | done | failed
    outcome TEXT NOT NULL DEFAULT '',  -- answer | form | inline | chat
    answer TEXT NOT NULL DEFAULT '',   -- what the agent said
    detail TEXT NOT NULL DEFAULT '{{}}', -- JSON: proposed, reason, form,
                                  -- applied {{old, new}}, chat prompt, usage
    error TEXT NOT NULL DEFAULT '',
    progress TEXT NOT NULL DEFAULT '{{}}',
    engine TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    owner TEXT NOT NULL DEFAULT '',    -- "<pid>:<token>" of the server
                                  -- process running the turn
    started_at TEXT NOT NULL,
    finished_at TEXT,
    dismissed_at TEXT             -- set on every row of a thread the author
                                  -- dismissed (hidden, never deleted);
                                  -- NULL again on Restore
);
CREATE INDEX IF NOT EXISTS idx_paragraph_comments_file
    ON paragraph_comments (manuscript_id, file, created_at);

-- Short reasons ticked on a redo (Q8b, Q11): one list per manuscript, most
-- recently used first; a blurb can be hidden, never deleted.
CREATE TABLE IF NOT EXISTS blurbs (
    {KNOWLEDGE_OBJECT_COLUMNS},
    manuscript_id TEXT NOT NULL,
    text TEXT NOT NULL,
    last_used TEXT,
    hidden INTEGER NOT NULL DEFAULT 0,
    UNIQUE (manuscript_id, text)
);

CREATE INDEX IF NOT EXISTS idx_workflow_instances_essay
    ON workflow_instances (manuscript_id, file, created_at);
CREATE INDEX IF NOT EXISTS idx_workflow_decisions_instance
    ON workflow_decisions (instance_id, created_at);
CREATE INDEX IF NOT EXISTS idx_step_changes_run
    ON step_changes (manuscript_id, run_id, seq);

-- A named snapshot of a manuscript's style laws (style_snapshots.py):
-- the set in force at a moment, under a name the author gives it, so the
-- set can be brought back. One row per snapshot; never edited, never
-- deleted.
CREATE TABLE IF NOT EXISTS style_snapshots (
    {KNOWLEDGE_OBJECT_COLUMNS},
    manuscript_id TEXT NOT NULL,
    name TEXT NOT NULL,           -- e.g. v1-2026-full-on-style-laws
    note TEXT NOT NULL DEFAULT '',
    UNIQUE (manuscript_id, name)
);

-- One row per law active when the snapshot was taken: its id, its
-- version then, and its words and scope then (a restore puts these back).
CREATE TABLE IF NOT EXISTS style_snapshot_laws (
    {KNOWLEDGE_OBJECT_COLUMNS},
    manuscript_id TEXT NOT NULL,
    snapshot_id TEXT NOT NULL,    -- style_snapshots.id
    law_id TEXT NOT NULL,         -- style_laws.id
    law_version INTEGER NOT NULL, -- style_laws.version at the snapshot
    aspect TEXT NOT NULL,
    statement TEXT NOT NULL,
    notes TEXT,
    overrides TEXT,
    guide_id TEXT,
    file TEXT,                    -- carried on a rename, as style_laws.file
    UNIQUE (snapshot_id, law_id)
);

-- A merge board (boards.py): one essay's current text beside up to two
-- past versions of it, frozen when the board is made, with the topic
-- match that colours its paragraphs. Removing a board stamps removed_at;
-- nothing is deleted.
CREATE TABLE IF NOT EXISTS boards (
    {KNOWLEDGE_OBJECT_COLUMNS},
    manuscript_id TEXT NOT NULL,
    file TEXT NOT NULL,           -- the essay, as the table of contents names it
    title TEXT NOT NULL,
    versions TEXT NOT NULL,       -- JSON list, oldest first, of objects with
                                  --   key, label, as_of, file, version_no,
                                  --   recorded_at, text
    topics TEXT NOT NULL DEFAULT '{{}}',   -- JSON object: topics (id, label)
                                  --   and paras (para id to topic ids);
                                  --   empty until matched
    match_state TEXT NOT NULL DEFAULT '',  -- '' | running | done | failed
    match_error TEXT NOT NULL DEFAULT '',
    match_owner TEXT NOT NULL DEFAULT '',  -- "<pid>:<token>" of the server running it
    match_started_at TEXT,
    matched_at TEXT,
    model TEXT NOT NULL DEFAULT '',
    cost_usd REAL,                -- the last run's estimated spend
    removed_at TEXT,
    para_ids TEXT NOT NULL DEFAULT 'text'  -- how paragraph ids are made:
                                  --   text, a hash of the paragraph (boards.para_id)
);
CREATE INDEX IF NOT EXISTS idx_boards_manuscript
    ON boards (manuscript_id, created_at);

-- A paragraph ticked done on a board; untick sets done = 0 (the row stays).
CREATE TABLE IF NOT EXISTS board_marks (
    {KNOWLEDGE_OBJECT_COLUMNS},
    board_id TEXT NOT NULL,       -- boards.id
    para_id TEXT NOT NULL,        -- e.g. t:3f9a0c12b7 (boards.para_id)
    done INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL,
    UNIQUE (board_id, para_id)
);
CREATE INDEX IF NOT EXISTS idx_triage_runs_lookup
    ON triage_runs (manuscript_id, triage_type, profile_id, profile_version, created_at);
CREATE INDEX IF NOT EXISTS idx_triage_assessments_lookup
    ON triage_assessments (manuscript_id, triage_type, object_id, created_at);
CREATE INDEX IF NOT EXISTS idx_triage_drafts_lookup
    ON triage_drafts (manuscript_id, triage_type, object_id);
CREATE INDEX IF NOT EXISTS idx_edit_events_item
    ON edit_events (manuscript_id, source, run, item_id);
CREATE INDEX IF NOT EXISTS idx_manuscript_versions_number
    ON manuscript_versions (manuscript_id, version_no);
CREATE INDEX IF NOT EXISTS idx_version_files_name
    ON version_files (manuscript_id, name);
"""


def now_iso() -> str:
    # Microsecond resolution: session boundaries and the events inside them
    # can land in the same second, and briefing cutoffs compare with '>'.
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def ko_fields(prefix: str) -> dict[str, Any]:
    """Fresh KnowledgeObject base fields.

    This is the single constructor of the KnowledgeObject base for every
    table in the schema, so it is also the single client-provenance stamp
    site: every row born after this change carries the join key naming
    the chat that produced it, with zero call-site edits and nothing to
    drift when a table is added (design §5.1). ~70 bytes and one dict
    lookup per row; it gates nothing, and an unresolved client
    contributes an empty `{}`, exactly as before."""
    from . import clients

    return {
        "id": new_id(prefix),
        "version": 1,
        "created_at": now_iso(),
        "created_by": getpass.getuser(),
        "schema_version": SCHEMA_VERSION,
        "metadata": json.dumps(clients.row_stamp()),
    }


# Tables whose rows originate from someone's judgment and carry provenance.
PROVENANCE_TABLES = (
    "declared_intents", "concept_nodes", "concept_edges",
    "style_laws", "editorial_beliefs", "evidence",
)

# Evidence provenance is fully determined by evidence_type. Most types record
# an author verdict or act; these are decisions made by AuthorLM itself.
SYSTEM_EVIDENCE_TYPES = {"episode_analysis", "deterministic_triage",
                         "extraction_adjudication"}


def _unicode_lower(value: Any) -> str | None:
    """Case-fold one SQL argument the same way Python does everywhere else
    in this codebase (`.lower()`), instead of SQLite's built-in `lower()`,
    which only knows ASCII. Registered over the name `LOWER` (see
    Database.__init__) so every existing `lower(...)` in a SQL string gets
    this behaviour automatically — no call site needs editing.

    Normalizes to NFC first: two names that render identically but differ
    in composed vs. decomposed accents (`ā` as one codepoint vs. 'a' +
    combining macron) must compare equal, or the same ASCII/Unicode split
    this function exists to close would just reopen one step later.
    """
    if value is None:
        return None
    return unicodedata.normalize("NFC", str(value)).lower()


def _fetchone(cursor: sqlite3.Cursor) -> Any:
    return cursor.fetchone()


def _fetchall(cursor: sqlite3.Cursor) -> Any:
    return cursor.fetchall()


def _cursor(cursor: sqlite3.Cursor) -> Any:
    return cursor


class Database:
    def __init__(self, path: Path):
        self.path = path
        # The performance log's aggregation dict lives on the instance
        # (dbperf.__doc__); `None` when [db] perf_log is false, which is
        # the whole of the off-switch — see `_run`. Built before the
        # connection, so anything the migration routes through this
        # class's own surface is timed like any other query.
        self._perf = dbperf.recorder_for(path)
        self.conn = sqlite3.connect(str(path))
        self.conn.row_factory = sqlite3.Row
        # SQLite's built-in lower() is ASCII-only and disagrees with
        # Python's str.lower() on exactly the non-Latin names this project
        # stores (e.g. Sanskrit terms). Overriding it here makes every
        # `lower(...)` already written in this module's SQL Unicode-aware
        # and NFC-normalized, matching Python-side comparisons (X7-11).
        self.conn.create_function("LOWER", 1, _unicode_lower, deterministic=True)
        # WAL: background watcher writes proceed alongside interactive reads.
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA busy_timeout=5000")
        self._transaction_depth = 0
        self.conn.executescript(SCHEMA)
        self._source_cache: dict[tuple[str, str], str] = {}
        self._migrate()
        self.conn.commit()

    def _columns(self, table: str) -> set[str]:
        return {r[1] for r in self.conn.execute(f"PRAGMA table_info({table})")}

    def _migrate(self) -> None:
        # Must run first: everything below addresses tables by their new names.
        self._migrate_beliefs_and_laws()
        manuscript_columns = self._columns("manuscripts")
        if "author" not in manuscript_columns:
            self.conn.execute(
                "ALTER TABLE manuscripts ADD COLUMN author TEXT NOT NULL DEFAULT ''"
            )
        if "copyright_owner" not in manuscript_columns:
            self.conn.execute(
                "ALTER TABLE manuscripts ADD COLUMN copyright_owner TEXT NOT NULL DEFAULT ''"
            )
        if "paperback_isbn" not in manuscript_columns:
            self.conn.execute(
                "ALTER TABLE manuscripts ADD COLUMN paperback_isbn TEXT NOT NULL DEFAULT ''"
            )
        if "hardcover_isbn" not in manuscript_columns:
            self.conn.execute(
                "ALTER TABLE manuscripts ADD COLUMN hardcover_isbn TEXT NOT NULL DEFAULT ''"
            )
        # Print geometry (the book profile): trim size in inches, and
        # whether the interior bleeds. Manuscript properties, like the
        # ISBNs — a trim size belongs to the edition, not to an export run.
        if "trim_width" not in manuscript_columns:
            self.conn.execute(
                "ALTER TABLE manuscripts ADD COLUMN trim_width REAL NOT NULL DEFAULT 0"
            )
            self.conn.execute(
                "ALTER TABLE manuscripts ADD COLUMN trim_height REAL NOT NULL DEFAULT 0"
            )
            self.conn.execute(
                "ALTER TABLE manuscripts ADD COLUMN bleed INTEGER NOT NULL DEFAULT 0"
            )
        # Publication identity the audiobook needs (audiobook-pipeline-
        # design §9): narrator and publisher for the credits and ID3
        # tags, the copyright year, and the language that EPUB used to
        # keep as an export setting — one copy, here.
        if "narrator" not in manuscript_columns:
            self.conn.execute(
                "ALTER TABLE manuscripts ADD COLUMN narrator TEXT NOT NULL DEFAULT ''"
            )
            self.conn.execute(
                "ALTER TABLE manuscripts ADD COLUMN publisher TEXT NOT NULL DEFAULT ''"
            )
            self.conn.execute(
                "ALTER TABLE manuscripts ADD COLUMN copyright_year INTEGER NOT NULL DEFAULT 0"
            )
            self.conn.execute(
                "ALTER TABLE manuscripts ADD COLUMN language TEXT NOT NULL DEFAULT ''"
            )
        if "aliases" not in self._columns("concept_nodes"):
            self.conn.execute(
                "ALTER TABLE concept_nodes ADD COLUMN aliases TEXT NOT NULL DEFAULT '[]'"
            )
        provenance_added = False
        for table in PROVENANCE_TABLES:
            if "source_id" not in self._columns(table):
                self.conn.execute(f"ALTER TABLE {table} ADD COLUMN source_id TEXT")
                provenance_added = True
        if "scope" not in self._columns("declared_intents"):
            self.conn.execute("ALTER TABLE declared_intents ADD COLUMN scope TEXT")
        if "status" not in self._columns("essay_summaries"):
            self.conn.execute(
                "ALTER TABLE essay_summaries ADD COLUMN status TEXT "
                "NOT NULL DEFAULT 'current'"
            )
        for column in ("sections_hash", "model"):
            if column not in self._columns("essay_summaries"):
                self.conn.execute(
                    f"ALTER TABLE essay_summaries ADD COLUMN {column} TEXT "
                    "NOT NULL DEFAULT ''"
                )
        if provenance_added:
            self._backfill_provenance()
        if "edit" not in self._columns("workflow_instances"):
            self.conn.execute(
                "ALTER TABLE workflow_instances ADD COLUMN edit TEXT "
                "NOT NULL DEFAULT '[]'")
        if "sources" not in self._columns("workflow_instances"):
            self.conn.execute(
                "ALTER TABLE workflow_instances ADD COLUMN sources TEXT "
                "NOT NULL DEFAULT '[]'")
        if "base_text" not in self._columns("workflow_instances"):
            self.conn.execute(
                "ALTER TABLE workflow_instances ADD COLUMN base_text TEXT")
        if "unit_before" not in self._columns("session_turns"):
            self.conn.execute(
                "ALTER TABLE session_turns ADD COLUMN unit_before TEXT "
                "NOT NULL DEFAULT ''")
        if "edits" not in self._columns("session_turns"):
            self.conn.execute(
                "ALTER TABLE session_turns ADD COLUMN edits TEXT "
                "NOT NULL DEFAULT '{}'")
        if "comment_id" in self._columns("doc_threads"):
            self._migrate_thread_origins()
        if "result" not in self._columns("workflow_jobs"):
            self.conn.execute(
                "ALTER TABLE workflow_jobs ADD COLUMN result TEXT "
                "NOT NULL DEFAULT '{}'")
        if "para_ids" not in self._columns("boards"):
            self._migrate_board_para_ids()
        if "dismissed_at" not in self._columns("paragraph_comments"):
            self.conn.execute(
                "ALTER TABLE paragraph_comments ADD COLUMN dismissed_at TEXT")
        if "law_id" not in self._columns("workflow_decisions"):
            self.conn.execute(
                "ALTER TABLE workflow_decisions ADD COLUMN law_id TEXT "
                "REFERENCES style_laws(id)")

    def _tables(self) -> set[str]:
        return {r[0] for r in self.conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'")}

    def _migrate_beliefs_and_laws(self) -> None:
        """2026-08-20 rename (docs/domain-vocabulary.md): the two rule tables
        were named for the opposite of what they hold. `editorial_policies`
        is 100% machine-inferred with confidence counters — beliefs;
        `style_elements` is author-ratified and binding — law. SCHEMA has
        already created the new tables empty by the time this runs, so each
        empty shell is dropped and the populated original renamed over it.
        No back-compat: nothing reads the old names after this."""
        tables = self._tables()
        for old, new in (("editorial_policies", "editorial_beliefs"),
                         ("style_elements", "style_laws")):
            if old not in tables:
                continue
            if new in tables:
                if self.conn.execute(
                        f"SELECT 1 FROM {new} LIMIT 1").fetchone() is not None:
                    raise RuntimeError(
                        f"cannot rename {old} → {new}: {new} already holds "
                        "rows; resolve by hand")
                self.conn.execute(f"DROP TABLE {new}")
            self.conn.execute(f"ALTER TABLE {old} RENAME TO {new}")
        if "supports_policy" in self._columns("evidence"):
            self.conn.execute("ALTER TABLE evidence "
                              "RENAME COLUMN supports_policy TO supports_belief")
        # Persisted enum values carrying the old word.
        for table, column, old, new in (
                ("evidence", "evidence_type", "policy_curation",
                 "belief_curation"),
                ("knowledge_proposals", "kind", "policy_revival",
                 "belief_revival"),
                ("guidance_history", "kind", "policy_reminder",
                 "belief_reminder")):
            self.conn.execute(
                f"UPDATE {table} SET {column} = ? WHERE {column} = ?",
                (new, old))

    def _migrate_board_para_ids(self) -> None:
        """boards: a paragraph's id was its place ("t.12"); it is now a
        hash of its text (boards.para_id). Every board's texts are frozen,
        so each old id maps to exactly one new one: the stored topic match
        and the done marks are rewritten through that map, and the
        para_ids column, added here, marks the move done."""
        import json

        from .boards import place_to_text_ids

        for board in self.conn.execute(
                "SELECT id, versions, topics FROM boards").fetchall():
            ids = place_to_text_ids(json.loads(board["versions"] or "[]"))
            topics = json.loads(board["topics"] or "{}")
            if topics.get("paras"):
                topics["paras"] = {ids.get(k, k): v
                                   for k, v in topics["paras"].items()}
                self.conn.execute("UPDATE boards SET topics = ? WHERE id = ?",
                                  (json.dumps(topics, ensure_ascii=False),
                                   board["id"]))
            for mark in self.conn.execute(
                    "SELECT id, para_id FROM board_marks WHERE board_id = ?",
                    (board["id"],)).fetchall():
                if mark["para_id"] in ids:
                    self.conn.execute(
                        "UPDATE board_marks SET para_id = ? WHERE id = ?",
                        (ids[mark["para_id"]], mark["id"]))
        self.conn.execute("ALTER TABLE boards ADD COLUMN para_ids TEXT "
                          "NOT NULL DEFAULT 'text'")

    def _migrate_thread_origins(self) -> None:
        """doc_threads: comment_id → (origin_type, origin_id). Every
        pre-existing thread was born from an author's Drive comment, so
        the migration is mechanical: origin_type='author_comment',
        origin_id=comment_id. SQLite cannot rewrite a UNIQUE constraint in
        place, so the table is rebuilt (design §6.1; no back-compat)."""
        cur = self.conn.execute("SELECT * FROM doc_threads")
        cols = [d[0] for d in cur.description]
        rows = [dict(zip(cols, r)) for r in cur.fetchall()]
        self.conn.execute("ALTER TABLE doc_threads RENAME TO doc_threads_legacy")
        self.conn.executescript(SCHEMA)  # recreates doc_threads in the new shape
        for r in rows:
            r["origin_type"] = "author_comment"
            r["origin_id"] = r.pop("comment_id")
            names = ", ".join(r)
            marks = ", ".join("?" for _ in r)
            self.conn.execute(
                f"INSERT INTO doc_threads ({names}) VALUES ({marks})",
                list(r.values()))
        self.conn.execute("DROP TABLE doc_threads_legacy")
        self.conn.commit()

    def _backfill_provenance(self) -> None:
        """One-shot provenance for rows that predate the sources registry.
        Concepts/edges the extractor produced belong to the system; the
        system's own pattern-inference evidence likewise; everything else
        was the author's judgment."""
        author = self.source("author")
        system = self.source("system")
        self.conn.execute(
            "UPDATE concept_nodes SET source_id = ? WHERE source_id IS NULL "
            "AND json_extract(metadata, '$.origin') = 'extracted'", (system,))
        self.conn.execute(
            "UPDATE concept_edges SET source_id = ? WHERE source_id IS NULL "
            "AND (status = 'inferred' "
            "     OR json_extract(metadata, '$.origin') = 'extracted')", (system,))
        placeholders = ", ".join("?" for _ in SYSTEM_EVIDENCE_TYPES)
        self.conn.execute(
            f"UPDATE evidence SET source_id = ? WHERE source_id IS NULL "
            f"AND evidence_type IN ({placeholders})",
            (system, *SYSTEM_EVIDENCE_TYPES))
        for table in PROVENANCE_TABLES:
            self.conn.execute(
                f"UPDATE {table} SET source_id = ? WHERE source_id IS NULL",
                (author,))

    def source(self, kind: str, name: str | None = None,
               detail: str | None = None) -> str:
        """Get-or-create a row in the sources registry; returns its id.
        `source_id` records whose judgment originated a knowledge object —
        ratification lives in reviews/evidence, never here."""
        if name is None:
            name = "authorlm" if kind == "system" else getpass.getuser()
        key = (kind, name)
        if key in self._source_cache:
            return self._source_cache[key]
        row = self.one(
            "SELECT id FROM sources WHERE kind = ? AND name = ?", (kind, name))
        if row:
            self._source_cache[key] = row["id"]
            return row["id"]
        fields = ko_fields("src")
        fields.update(kind=kind, name=name, detail=detail)
        self.insert("sources", fields)
        self._source_cache[key] = fields["id"]
        return fields["id"]

    # ------------------------------------------------- timed query surface
    #
    # Every read and write the domain layer issues goes through `_run`, so
    # the always-on performance log (dbperf) sees it with no call-site
    # edits. Row materialization is INSIDE the measured window — a SELECT's
    # cost is mostly `fetchall`, and timing only `execute` would report the
    # cheap half. `finally`, so a query that raises is still measured: a
    # statement that took five seconds and then failed is exactly the one
    # worth seeing.

    def _run(self, sql: str, args, finish) -> Any:
        if self._perf is None:
            return finish(self.conn.execute(sql, args))
        started = time.perf_counter()
        try:
            return finish(self.conn.execute(sql, args))
        finally:
            self._perf.record(sql, time.perf_counter() - started)

    def _commit(self) -> None:
        """The commit is a real, separately-attributable cost (fsync), and
        it is not a statement anyone wrote — hence its own shape."""
        if self._perf is None:
            self.conn.commit()
            return
        started = time.perf_counter()
        try:
            self.conn.commit()
        finally:
            self._perf.record(dbperf.COMMIT_SHAPE,
                              time.perf_counter() - started)

    def insert(self, table: str, row: dict[str, Any]) -> str:
        if table == "evidence" and not row.get("source_id"):
            kind = ("system" if row.get("evidence_type") in SYSTEM_EVIDENCE_TYPES
                    else "author")
            row["source_id"] = self.source(kind)
        cols = ", ".join(row)
        placeholders = ", ".join("?" for _ in row)
        self._run(
            f"INSERT INTO {table} ({cols}) VALUES ({placeholders})",
            list(row.values()), _cursor,
        )
        if not self._transaction_depth:
            self._commit()
        return row["id"]

    def update(self, table: str, obj_id: str, changes: dict[str, Any]) -> None:
        """Evolve a mutable knowledge object, bumping its version."""
        sets = ", ".join(f"{c} = ?" for c in changes)
        self._run(
            f"UPDATE {table} SET {sets}, version = version + 1 WHERE id = ?",
            [*changes.values(), obj_id], _cursor,
        )
        if not self._transaction_depth:
            self._commit()

    @contextmanager
    def transaction(self):
        """Make existing insert/update-based domain verbs atomic as a group."""
        outermost = self._transaction_depth == 0
        if outermost:
            # Timed on purpose: BEGIN IMMEDIATE takes the write lock and can
            # sit on `busy_timeout` behind another process. The body is NOT
            # timed as a unit — that would double-count every query inside it.
            self._run(dbperf.BEGIN_SHAPE, (), _cursor)
        self._transaction_depth += 1
        try:
            yield
        except BaseException:
            self._transaction_depth -= 1
            if outermost:
                self.conn.rollback()
                self._source_cache.clear()
            raise
        else:
            self._transaction_depth -= 1
            if outermost:
                self._commit()

    def one(self, sql: str, args: tuple = ()) -> sqlite3.Row | None:
        return self._run(sql, args, _fetchone)

    def all(self, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
        return self._run(sql, args, _fetchall)


def loads(value: str | None, default: Any) -> Any:
    if not value:
        return default
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        return default
