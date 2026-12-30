"""The application API — the single logic layer beneath every surface.

P11 (Common Core §1.12A): CLI, MCP server, and conversational skills are
logic-free wrappers over this module. Functions take a `Database` plus a
manuscript row (dict) and return plain dicts/lists that serialize cleanly
to JSON; errors are raised as ValueError/LookupError with author-readable
messages for the surface to present.

Anything not yet routed through here still lives in the module layer
(concepts, beliefs, proposals, sessions, docs, extraction, analysis) —
this facade composes those; it never duplicates them.
"""

from __future__ import annotations

import contextlib
import difflib
import io
import json
import os
import re
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from . import clients
from . import concepts as cg
from . import terms
from . import form_grammar
from .concepts import _compact_concept, _compact_edge, _preview
from . import beliefs as bel
from . import proposals as prop
from . import sessions as ses
from .analysis import analyze_pending, find_precedents
from .briefing import build_briefing
from .collect import _media_not_ready, collect
from .db import Database, ko_fields, loads, now_iso
from .docs import _resolve_relpath
from .guidance import (GUIDANCE_KINDS, _GUIDANCE_KINDS_SQL, generate_guidance,
                       intent_coverage_notes)
from . import triage as triage_service
from .llm import LLMClient
from .normalize import clamp, normalize_markdown
from .sessions import NO_EPISODE
from .summaries import drafting_context_for_write_status, drafting_context_for_writeup
from . import revisions
from .revisions import (
    MARKER, PLACEHOLDER, _version_text, is_placeholder, marker_present,
    read_manuscript_files,
)
# The filter pass's two collaborators, at module scope because its
# verbs are ordinary members of this module rather than a lazily
# reached corner. `passes` imports `api` only from inside function
# bodies and `staging` imports neither, so no cycle is created.
from . import passes
from . import readings
from . import staging
from . import structure

__all__ = [
    "open_db", "load_config", "make_llm",
    "list_manuscripts", "get_manuscript", "register_manuscript",
    "manuscript_metadata",
    "update_manuscript_metadata", "resolve_file",
    "status", "ensure_session", "close_session", "expire_idle_session",
    "declare_intent", "intent_preview", "complete_intent", "abandon_intent",
    "list_intents", "collect", "guide", "review", "get_briefing",
    "analyze", "diff_versions", "get_version", "restore_version",
    "list_concepts", "show_concept",
    "add_concept", "link_concepts", "confirm_concept", "retire_concept",
    "confirm_edge", "reject_edge", "list_proposals", "reconcile_proposals", "screen_proposals",
    "resolve_proposal",
    "list_beliefs", "run_extraction", "get_plan", "get_doc_links",
    "scope_intent", "scope_evidence", "scope_tally",
    "write_start", "write_intents", "write_plan", "write_status",
    "write_propose",
    "write_draft",
    "write_accept", "write_reject", "write_learn", "write_complete",
    "write_abandon", "write_digest", "get_profile",
    "stage_revisions", "resolve_revisions",
]


# ------------------------------------------------------------- foundations

class MissingDatabase(RuntimeError):
    """The workspace has no database file, and the caller did not ask to
    create one. A RuntimeError so the MCP guard renders it as a tool error
    instead of crashing the server; `.path` is the file that was expected."""

    def __init__(self, path: Path, message: str):
        super().__init__(message)
        self.path = path


def resolve_workspace(workspace: str | None = None) -> tuple[Path, str]:
    """The workspace directory and where it came from.

    Precedence: an explicit argument (the CLI's `-w`), then the
    `AUTHORLM_WORKSPACE` environment variable — a real export or the
    checkout's `.env`, which `paths.load_env` reads first — then the
    home directory. The source matters as much as the path: a `.env`
    pointer is a standing claim that a database exists there, so a
    missing file under it means an unmounted drive, not a fresh install
    (`cli._open_db`)."""
    from . import paths

    if workspace:
        return Path(workspace).expanduser().resolve(), "flag"
    paths.load_env()
    pointed = os.environ.get(paths.WORKSPACE_ENV, "").strip()
    if pointed:
        return Path(pointed).expanduser().resolve(), "env"
    return Path.home(), "default"


def db_path(workspace: str | Path | None = None) -> Path:
    base = resolve_workspace(str(workspace) if workspace else None)[0]
    return base / ".authorlm" / "authorlm.db"


def open_db(workspace: str | None = None, *, create: bool = False) -> Database:
    """Open the workspace's database. Refuses to invent one: opening used
    to mkdir and run the schema unconditionally, which is how a typo'd
    `-w` or an unmounted volume produced a silent, empty second database.
    Now the file must exist unless `create=True`, which only the verbs
    that mean to start a workspace pass (`init` with an explicit `-w`,
    `setup`, and tests building a fixture)."""
    path = db_path(workspace)
    if not path.exists() and not create:
        raise MissingDatabase(
            path, f"no database at {path}. Run 'authorlm setup' to create "
                  f"one, or mount the volume that holds it.")
    path.parent.mkdir(parents=True, exist_ok=True)
    return Database(path)


def load_config(workspace: str | None = None) -> dict:
    """Load the project's config.toml, matching cli._load_config exactly.

    `workspace` is accepted for signature compatibility with callers that
    also pass it to `open_db` (workspace state and project config are two
    different homes — see authorlm/paths.py) but is otherwise unused:
    config resolution goes through `paths.config_path()` (the
    AUTHORLM_CONFIG override, else the project's config.toml) after
    `paths.load_env()` populates the environment from .env. This used to
    diverge from cli._load_config, which read this project config all
    along — the divergence silently left the LLM off on the MCP server
    and the triage app while the CLI had it on (ORCH-3)."""
    from . import paths

    paths.load_env()
    toml_path = paths.config_path()
    if toml_path.exists():
        import tomllib
        try:
            return tomllib.loads(toml_path.read_text())
        except tomllib.TOMLDecodeError as err:
            print(f"warning: could not parse {toml_path} ({err}); ignoring.",
                  file=sys.stderr)
    return {}


def make_llm(workspace: str | None = None) -> LLMClient:
    return LLMClient(load_config(workspace))


def list_manuscripts(db: Database) -> list[dict]:
    return [
        manuscript_metadata(dict(r))
        for r in db.all("SELECT * FROM manuscripts ORDER BY name")
    ]


def get_manuscript(db: Database, name: str | None = None) -> dict:
    if name:
        row = db.one("SELECT * FROM manuscripts WHERE name = ?", (name,))
        if not row:
            raise LookupError(f"no manuscript named '{name}'")
        return dict(row)
    rows = db.all("SELECT * FROM manuscripts")
    if not rows:
        raise LookupError("no manuscript registered")
    if len(rows) > 1:
        names = ", ".join(r["name"] for r in rows)
        raise LookupError(f"multiple manuscripts ({names}) — specify one")
    return dict(rows[0])


def register_manuscript(db: Database, name: str, path: str,
                        author: str = "",
                        copyright_owner: str = "",
                        paperback_isbn: str = "",
                        hardcover_isbn: str = "",
                        trim_size: str = "",
                        bleed: bool | str = False,
                        extraction: bool = True) -> dict:
    """Register one manuscript and its canonical publication identity.

    `extraction=False` registers it with concept extraction switched off
    for this manuscript alone (`extraction.manuscript_extraction_enabled`)
    — a machine-kept manuscript beside books that keep extracting."""
    root = Path(path).resolve()
    if not root.is_dir():
        raise ValueError(f"{root} is not a directory")
    if db.one("SELECT id FROM manuscripts WHERE name = ?", (name,)):
        raise ValueError(f"manuscript '{name}' is already registered")
    paperback_isbn = _normalize_isbn13(paperback_isbn)
    hardcover_isbn = _normalize_isbn13(hardcover_isbn)
    _validate_format_isbns(paperback_isbn, hardcover_isbn)
    trim_width, trim_height = parse_trim_size(trim_size)
    row = ko_fields("ms")
    row.update(
        name=name, path=str(root), author=author.strip(),
        copyright_owner=copyright_owner.strip(),
        paperback_isbn=paperback_isbn,
        hardcover_isbn=hardcover_isbn,
        trim_width=trim_width, trim_height=trim_height,
        bleed=int(parse_bleed(bleed)))
    db.insert("manuscripts", row)
    if not extraction:
        from .extraction import set_manuscript_extraction

        set_manuscript_extraction(db, row, False)
    # A manuscript registered from now on has document ids from its first
    # collect. One with no such key in its metadata existed before the
    # setting and is off (docs.document_ids_enabled).
    from . import docs

    docs._write_setting(db, row, True)
    return dict(row)


def manuscript_metadata(manuscript: dict) -> dict:
    """The manuscript identity shared by publication and every surface."""
    return {
        "id": manuscript["id"],
        "name": manuscript["name"],
        "path": manuscript["path"],
        "author": manuscript.get("author", ""),
        "copyright_owner": manuscript.get("copyright_owner", ""),
        "paperback_isbn": manuscript.get("paperback_isbn", ""),
        "hardcover_isbn": manuscript.get("hardcover_isbn", ""),
        "trim_size": format_trim_size(manuscript.get("trim_width", 0),
                                      manuscript.get("trim_height", 0)),
        "trim_width": float(manuscript.get("trim_width", 0) or 0),
        "trim_height": float(manuscript.get("trim_height", 0) or 0),
        "bleed": bool(manuscript.get("bleed", 0)),
        "narrator": manuscript.get("narrator", "") or "",
        "publisher": manuscript.get("publisher", "") or "",
        "copyright_year": int(manuscript.get("copyright_year", 0) or 0),
        "language": manuscript.get("language", "") or "",
    }


def parse_copyright_year(value) -> int:
    """A four-digit year, or 0 to clear. Refuses anything else."""
    text = str(value or "").strip()
    if not text:
        return 0
    if not re.fullmatch(r"\d{4}", text):
        raise ValueError("copyright year is four digits, e.g. 2026")
    return int(text)


def parse_language(value: str) -> str:
    """A BCP-47-shaped language tag ('en', 'en-US'), lowercased subtag
    first; empty clears."""
    text = (value or "").strip()
    if not text:
        return ""
    if not re.fullmatch(r"[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*", text):
        raise ValueError("language is a code such as 'en' or 'en-US'")
    head, _, rest = text.partition("-")
    return head.lower() + (f"-{rest}" if rest else "")


# KDP's accepted trim range, inches (width, height).
KDP_TRIM_MIN = (4.0, 6.0)
KDP_TRIM_MAX = (8.5, 11.69)


def parse_trim_size(value: str | None) -> tuple[float, float]:
    """'6x9', '6 x 9', '6in x 9in', '6×9' → (6.0, 9.0) inches. Empty
    clears (0, 0). Refuses anything outside KDP's accepted range."""
    text = (value or "").strip().lower()
    if not text:
        return 0.0, 0.0
    m = re.fullmatch(
        r"(\d+(?:\.\d+)?)\s*(?:in|\"|inch(?:es)?)?\s*[x×by]+\s*"
        r"(\d+(?:\.\d+)?)\s*(?:in|\"|inch(?:es)?)?", text)
    if not m:
        raise ValueError("trim size is WIDTHxHEIGHT in inches, e.g. 6x9")
    width, height = float(m.group(1)), float(m.group(2))
    if not (KDP_TRIM_MIN[0] <= width <= KDP_TRIM_MAX[0]
            and KDP_TRIM_MIN[1] <= height <= KDP_TRIM_MAX[1]):
        raise ValueError(
            f"trim size {width:g}x{height:g} is outside the print range "
            f"({KDP_TRIM_MIN[0]:g}x{KDP_TRIM_MIN[1]:g} to "
            f"{KDP_TRIM_MAX[0]:g}x{KDP_TRIM_MAX[1]:g} inches)")
    return width, height


def format_trim_size(width, height) -> str:
    width, height = float(width or 0), float(height or 0)
    return f"{width:g}x{height:g}" if width and height else ""


def parse_bleed(value) -> bool:
    if isinstance(value, bool):
        return value
    text = str(value or "").strip().lower()
    if text in ("", "0", "no", "false", "off"):
        return False
    if text in ("1", "yes", "true", "on"):
        return True
    raise ValueError("bleed is yes or no")


def _normalize_isbn13(value: str) -> str:
    """Canonical ISBN-13 digits, with syntax and checksum validation."""
    value = value.strip()
    if not value:
        return ""
    if not re.fullmatch(r"[0-9 -]+", value):
        raise ValueError("ISBN must contain only digits, spaces, or hyphens")
    digits = re.sub(r"[ -]", "", value)
    if len(digits) != 13:
        raise ValueError("ISBN must contain exactly 13 digits")
    if not digits.startswith(("978", "979")):
        raise ValueError("ISBN-13 must begin with 978 or 979")
    total = sum(int(digit) * (1 if index % 2 == 0 else 3)
                for index, digit in enumerate(digits[:12]))
    if (10 - total % 10) % 10 != int(digits[-1]):
        raise ValueError("ISBN-13 checksum is invalid")
    return digits


def _validate_format_isbns(paperback_isbn: str,
                           hardcover_isbn: str) -> None:
    """Each physical format must have its own ISBN when both are present."""
    if paperback_isbn and paperback_isbn == hardcover_isbn:
        raise ValueError("paperback and hardcover ISBNs must be different")


def update_manuscript_metadata(db: Database, manuscript: dict,
                               author: str | None = None,
                               copyright_owner: str | None = None,
                               paperback_isbn: str | None = None,
                               hardcover_isbn: str | None = None,
                               trim_size: str | None = None,
                               bleed: bool | str | None = None,
                               narrator: str | None = None,
                               publisher: str | None = None,
                               copyright_year: int | str | None = None,
                               language: str | None = None,
                               extraction: bool | str | None = None,
                               document_ids: bool | str | None = None,
                               agent_edits: str | None = None) -> dict:
    """Update publication identity without exposing the internal KO metadata.

    `extraction` and `document_ids` (on/off) are the two settings here
    that are not identity: the per-manuscript concept-extraction switch
    and the document ids setting (`docs.set_document_ids`; turning it on
    backs the database up first, then seeds the rows). Both live in the
    KO metadata and are written through their own doors. When
    `document_ids` is given the result carries what that door did, as
    `document_ids`. `agent_edits` (forms | direct) is how an agent's edit
    reaches a chapter in the book workflow (`book.set_agent_edits`); the
    result carries what changed as `agent_edits`."""
    changes = {}
    if agent_edits is not None and str(agent_edits).strip().lower() not in (
            "forms", "direct"):
        raise ValueError("agent-edits is forms or direct")
    if document_ids is not None:
        if isinstance(document_ids, bool):
            ids_switch = document_ids
        elif str(document_ids).strip().lower() in ("on", "off"):
            ids_switch = str(document_ids).strip().lower() == "on"
        else:
            raise ValueError("document-ids is on or off")
    if extraction is not None:
        from .extraction import set_manuscript_extraction

        if isinstance(extraction, bool):
            switch = extraction
        elif str(extraction).strip().lower() in ("on", "off"):
            switch = str(extraction).strip().lower() == "on"
        else:
            raise ValueError("extraction is on or off")
    if trim_size is not None:
        changes["trim_width"], changes["trim_height"] = parse_trim_size(
            trim_size)
    if bleed is not None:
        changes["bleed"] = int(parse_bleed(bleed))
    if author is not None:
        changes["author"] = author.strip()
    if copyright_owner is not None:
        changes["copyright_owner"] = copyright_owner.strip()
    if paperback_isbn is not None:
        changes["paperback_isbn"] = _normalize_isbn13(paperback_isbn)
    if hardcover_isbn is not None:
        changes["hardcover_isbn"] = _normalize_isbn13(hardcover_isbn)
    if narrator is not None:
        changes["narrator"] = narrator.strip()
    if publisher is not None:
        changes["publisher"] = publisher.strip()
    if copyright_year is not None:
        changes["copyright_year"] = parse_copyright_year(copyright_year)
    if language is not None:
        changes["language"] = parse_language(language)
    if (not changes and extraction is None and document_ids is None
            and agent_edits is None):
        raise ValueError(
            "provide --author, --copyright-owner, --paperback-isbn, "
            "--hardcover-isbn, --trim-size, --bleed, --narrator, "
            "--publisher, --copyright-year, and/or --language")
    _validate_format_isbns(
        changes.get("paperback_isbn", manuscript.get("paperback_isbn", "")),
        changes.get("hardcover_isbn", manuscript.get("hardcover_isbn", "")))
    if changes:
        db.update("manuscripts", manuscript["id"], changes)
        manuscript.update(changes)
    if extraction is not None:
        set_manuscript_extraction(db, manuscript, switch)
    identity = manuscript_metadata(manuscript)
    if document_ids is not None:
        from . import docs

        identity["document_ids"] = docs.set_document_ids(
            db, manuscript, ids_switch)
    if agent_edits is not None:
        from . import book

        identity["agent_edits"] = book.set_agent_edits(
            db, manuscript, str(agent_edits))
    return identity


def resolve_file(db: Database, path: str) -> dict | None:
    """The registered manuscript whose directory contains `path` (or whose
    files include the bare filename)."""
    target = Path(path)
    for manuscript in list_manuscripts(db):
        root = Path(manuscript["path"])
        try:
            target.resolve().relative_to(root.resolve())
            return manuscript
        except ValueError:
            pass
        if not target.is_absolute() and (root / target).exists():
            return manuscript
        if target.name and (root / target.name).exists():
            return manuscript
    return None


# ------------------------------------------------------------------ state

def status(db: Database, manuscript: dict) -> dict:
    mid = manuscript["id"]
    session = ses.active_session(db, mid)
    counts = {"manuscript_versions": revisions.count_versions(db, mid)}
    counts.update({
        table: db.one(
            f"SELECT COUNT(*) AS n FROM {table} WHERE manuscript_id = ?", (mid,)
        )["n"]
        for table in (
            "editorial_transitions", "editorial_episodes",
            "declared_intents", "concept_nodes", "concept_edges",
            "editorial_beliefs", "guidance_history", "editorial_reviews",
            "evidence", "knowledge_proposals",
        )
    })
    # Open [Footnote: …] / [Explain: …] / [Suggestion: …] tags ride here (footnote design
    # §8): the author learns about an undrafted request without having
    # to remember to ask.
    from . import directive_tags

    try:
        open_tags = directive_tags.open_report(Path(manuscript["path"]))
    except OSError:
        open_tags = []
    return {
        "manuscript": manuscript_metadata(manuscript),
        "session": dict(session) if session else None,
        "counts": counts,
        "directives": open_tags,
        "media": _media_not_ready(manuscript),
    }


def ensure_session(db: Database, manuscript: dict) -> tuple[dict, bool]:
    """Active session, creating one lazily if needed (conversational
    surfaces bind on first substantive call).

    The chat that is speaking is resolved internally (`clients.current()`)
    and appended to `metadata.clients`. A LIST, not a single id: an
    AuthorLM session is a shared ambient work period, so several chats
    legitimately share one, and the old single `client_session` string
    could only ever record the first. This is where the reconstruction
    payload lives — label, start time, transcript path — one copy per
    client per session rather than one per row."""
    session = ses.active_session(db, manuscript["id"])
    if session:
        return clients.record_session_client(db, session), False
    session = ses.start_session(db, manuscript["id"])
    return clients.record_session_client(db, session), True


def close_session(db: Database, manuscript: dict, ended_at: str | None = None) -> dict:
    return ses.end_session(db, manuscript["id"], ended_at=ended_at)


def expire_idle_session(db: Database, manuscript: dict, config: dict) -> dict | None:
    """Close the active session retroactively if idle past the configured
    threshold. Returns {session, last_activity, idle_hours} when expired."""
    from datetime import datetime, timezone

    session = ses.active_session(db, manuscript["id"])
    if not session:
        return None
    idle_hours = config.get("session", {}).get("idle_hours", 3)
    candidates = [session["started_at"]]
    recorded = revisions.last_recorded_at(db, session["id"])
    if recorded:
        candidates.append(recorded)
    for table in ("guidance_history", "declared_intents"):
        row = db.one(
            f"SELECT MAX(created_at) AS latest FROM {table} WHERE session_id = ?",
            (session["id"],),
        )
        if row and row["latest"]:
            candidates.append(row["latest"])
    last = max(candidates)
    for fmt in ("%Y-%m-%dT%H:%M:%S.%fZ", "%Y-%m-%dT%H:%M:%SZ"):
        try:
            last_dt = datetime.strptime(last, fmt).replace(tzinfo=timezone.utc)
            break
        except ValueError:
            continue
    else:
        return None
    idle = (datetime.now(timezone.utc) - last_dt).total_seconds() / 3600
    if idle < idle_hours:
        return None
    ses.end_session(db, manuscript["id"], ended_at=last)
    return {"session": dict(session), "last_activity": last, "idle_hours": idle}


# ---------------------------------------------------------------- intents

def intent_preview(db: Database, manuscript: dict, statement: str) -> dict:
    """Deterministic, zero-token feedback for a declared intent: matched
    concepts with state, or fuzzy suggestions when nothing matches."""
    mid = manuscript["id"]
    nodes = [dict(n) for n in db.all(
        "SELECT * FROM concept_nodes WHERE manuscript_id = ? AND status != 'retired'",
        (mid,),
    )]
    if not nodes:
        return {"matched": [], "suggestions": [], "graph_empty": True}
    matched = []
    for node in nodes:
        if not any(terms.concept_pattern(nm).search(statement)
                   for nm in cg.node_names(node)):
            continue
        entry: dict[str, Any] = {
            "name": node["name"], "status": node["status"],
            "introduced_in": node["introduced_in"],
        }
        if node["status"] != "realized":
            neighbors = db.all(
                "SELECT id FROM concept_edges WHERE manuscript_id = ? "
                "AND status NOT IN ('rejected', 'retired') AND relation != 'co_occurs' "
                "AND (from_node = ? OR to_node = ?)",
                (mid, node["id"], node["id"]),
            )
            precedents = find_precedents(db, mid, node["id"], limit=1)
            entry["relationships"] = len(neighbors)
            entry["precedent"] = precedents[0]["label"] if precedents else None
        matched.append(entry)
    suggestions: list[str] = []
    if not matched:
        lower_map = {n["name"].lower(): n["name"] for n in nodes}
        for word in re.findall(r"[A-Za-z][A-Za-z-]{3,}", statement):
            for hit in difflib.get_close_matches(word.lower(), list(lower_map), n=1, cutoff=0.7):
                if lower_map[hit] not in suggestions:
                    suggestions.append(lower_map[hit])
    return {"matched": matched[:5], "suggestions": suggestions[:3], "graph_empty": False}


def _scope_ruling(before: str | None, after: str | None) -> dict:
    """One entry of `metadata.scope_history` — the record that the author
    DECIDED where a goal lives. Spelled once, because `_scope_ruled`
    reads it and the two must not drift: for a book-wide ruling both ends
    are null, and the entry's existence is the only thing that
    distinguishes the decision from the default."""
    return {"from": before, "to": after, "at": now_iso(),
            "by": clients.current().key()}


def declare_intent(db: Database, manuscript: dict, statement: str,
                   scope: str | None = None, book_wide: bool = False) -> dict:
    """`scope` is where the goal applies: a file, a toc opener (which
    covers every essay beneath it), or None for manuscript-wide. It is
    what `write start` derives the writeup's intents from, so an absent
    scope now has a consequence — every future writeup carries the goal
    — and both surfaces say so at declaration time (design §15.17, Q2).

    `book_wide` is the author EXPLICITLY choosing the whole book, which
    is a different act from not naming a place at all. Both leave `scope`
    NULL, so the ruling is recorded in `metadata.scope_history` exactly as
    `intent scope --book-wide` records it — otherwise every deliberate
    book-wide declaration would land straight back on the triage sheet as
    "no place", and the author's sitting would refill as fast as they
    emptied it. An ABSENT flag records nothing: a default is not a
    decision, and the sheet is right to ask about it."""
    if scope is not None:
        scope = _resolve_relpath(manuscript, scope)
    row = ses.declare_intent(db, manuscript["id"], statement, scope=scope)
    if book_wide and scope is None:
        meta = loads(row["metadata"], {}) or {}
        meta["scope_history"] = [_scope_ruling(None, None)]
        db.update("declared_intents", row["id"],
                  {"metadata": json.dumps(meta)})
        row = dict(row)
        row["metadata"] = json.dumps(meta)
    return {
        "intent": dict(row),
        "preview": intent_preview(db, manuscript, statement),
        "in_session": ses.active_session(db, manuscript["id"]) is not None,
    }


def _find_intent(db: Database, manuscript: dict, prefix: str) -> dict:
    rows = db.all(
        "SELECT * FROM declared_intents WHERE manuscript_id = ? AND id LIKE ?",
        (manuscript["id"], f"%{prefix}%"),
    )
    if not rows:
        raise LookupError(f"no intent matching '{prefix}'")
    if len(rows) > 1:
        raise LookupError(f"'{prefix}' is ambiguous ({len(rows)} intents)")
    return dict(rows[0])


def complete_intent(db: Database, manuscript: dict, prefix: str,
                    outcome: str | None, llm: LLMClient | None = None) -> dict:
    intent = _find_intent(db, manuscript, prefix)
    if intent["status"] != "active":
        raise ValueError(f"intent is already {intent['status']}")
    # Q4: closing an intent closes every open episode for it, and a
    # frozen member whose intent completes becomes a stale_member on
    # every open writeup that ratified it. One query stops the author
    # discovering that one `write status` at a time. A warning: the
    # completion is theirs to make.
    held = _writeups_holding(db, manuscript, intent["id"])
    ses.complete_intent(db, intent, outcome)
    analysis = analyze_pending(db, manuscript, llm) if llm and llm.enabled else []
    return {"intent": intent, "analysis": analysis, "held_by": held}


def _writeups_holding(db: Database, manuscript: dict, intent_id: str) -> list:
    """Active writeups carrying this intent as a ratified member."""
    out = []
    for row in db.all(
            "SELECT * FROM writeups WHERE manuscript_id = ? AND status = 'active'",
            (manuscript["id"],)):
        block = loads(row["metadata"], {}).get("intents") or {}
        if (block.get("state") == "frozen"
                and any(m["id"] == intent_id
                        for m in block.get("members") or [])):
            out.append({"writeup": row["id"], "file": row["file"]})
    return out


def abandon_intent(db: Database, manuscript: dict, prefix: str,
                   reason: str | None) -> dict:
    intent = _find_intent(db, manuscript, prefix)
    if intent["status"] != "active":
        raise ValueError(f"intent is already {intent['status']}")
    ses.abandon_intent(db, intent, reason)
    return {"intent": intent}


def _scope_target(manuscript: dict, scope: str | None,
                  chapter: str | None, manuscript_wide: bool) -> str | None:
    """Exactly one of the three, resolved and validated. A `--chapter`
    target must be a toc OPENER — a file with children — or the word
    means nothing: scoping to a leaf essay is `--scope`."""
    from .revisions import read_manuscript_files
    from .structure import _toc_chapters, TOC_FILENAME

    given = [bool(scope), bool(chapter), bool(manuscript_wide)]
    if sum(given) != 1:
        raise ValueError(
            "name exactly one place: --scope <file> (this essay), "
            "--chapter <opener> (every essay beneath it), or --manuscript "
            "(the whole book).")
    if manuscript_wide:
        return None
    target = _resolve_relpath(manuscript, scope or chapter)
    # §2.5 row 31: an intent scoped to the dictionary means nothing —
    # there is no writing to route there. Same helper as the filter and
    # lens refusals, so the three cannot drift.
    structure.refuse_sidecar(Path(target).name)
    if chapter:
        files = read_manuscript_files(Path(manuscript["path"]))
        children = [c["file"] for c in
                    _toc_chapters(files.get(TOC_FILENAME) or "")
                    if c.get("parent") == target]
        if not children:
            raise ValueError(
                f"{target} has no essays beneath it in toc.toml, so "
                f"--chapter names nothing. Scope it to the essay itself "
                f"(--scope {target}), or make it a part opener first.")
    return target


def scope_intent(db: Database, manuscript: dict, prefix: str,
                 scope: str | None = None, chapter: str | None = None,
                 manuscript_wide: bool = False) -> dict:
    """(Re)place an existing intent. Metadata-forward, never rewriting:
    episodes keep their transitions, completed writeups keep their frozen
    member records with the tier as it stood, and `metadata.scope_history`
    records the move with the client that made it. Active writeups
    holding the intent as a frozen member are returned so the caller can
    say they are unaffected — which is exactly why the member record
    freezes the tier (design-intent-scope §4.3)."""
    intent = _find_intent(db, manuscript, prefix)
    if intent["status"] != "active":
        raise ValueError(
            f"intent {intent['id']} is {intent['status']} — scope places "
            f"where FUTURE work routes, and there is none for a "
            f"{intent['status']} goal.")
    target = _scope_target(manuscript, scope, chapter, manuscript_wide)
    meta = loads(intent["metadata"], {}) or {}
    history = meta.get("scope_history") or []
    history.append(_scope_ruling(intent["scope"], target))
    meta["scope_history"] = history
    db.update("declared_intents", intent["id"],
              {"scope": target, "metadata": json.dumps(meta)})
    holding = []
    for row in db.all(
            "SELECT * FROM writeups WHERE manuscript_id = ? AND status = 'active'",
            (manuscript["id"],)):
        block = loads(row["metadata"], {}).get("intents") or {}
        member = next((m for m in block.get("members") or []
                       if m["id"] == intent["id"]), None)
        if member and block.get("state") == "frozen":
            holding.append({"writeup": row["id"], "file": row["file"],
                            "tier": member["tier"], "scope": member["scope"]})
    return {"intent": {**intent, "scope": target}, "was": intent["scope"],
            "scope": target, "frozen_in": holding}


def _scope_ruled(intent: dict) -> bool:
    """Whether the author has RULED on where this goal lives.

    Not the same question as "does it have a scope". `intent scope <id>
    --book-wide` writes NULL over NULL — correctly, because book-wide IS
    the absent scope — and records the move in `metadata.scope_history`.
    So the history entry is the only trace a ruling leaves, and without
    reading it a goal the author deliberately made book-wide is
    indistinguishable from one nobody has ever placed. Those two mean
    opposite things: the first is a decision the author wants to see
    counted, the second is work still to do.

    Any entry counts, including the null → null one. Found live: after
    the author ruled 23 intents book-wide, the triage sheet offered all
    23 back to them and the closing number could not be computed."""
    if intent.get("scope"):
        return True
    return bool((loads(intent.get("metadata"), {}) or {}).get("scope_history"))


def scope_tally(db: Database, manuscript: dict) -> dict:
    """The scope triage's closing numbers. `ruled_book_wide` is the one
    that matters: those are the goals every future writeup will carry, by
    the author's decision rather than by default."""
    rows = [dict(r) for r in db.all(
        "SELECT * FROM declared_intents WHERE manuscript_id = ? "
        "AND status = 'active'", (manuscript["id"],))]
    scoped = [r for r in rows if r["scope"]]
    unscoped = [r for r in rows if not r["scope"]]
    ruled = [r for r in unscoped if _scope_ruled(r)]
    return {"active": len(rows), "scoped": len(scoped),
            "ruled_book_wide": len(ruled),
            "no_place": len(unscoped) - len(ruled)}


def scope_evidence(db: Database, manuscript: dict,
                   prefix: str | None = None) -> list[dict]:
    """The one-time scope triage's read (design-intent-scope §4.1): for
    each active unscoped intent, the files its episodes ACTUALLY touched,
    the writeups bound to it, and a deterministic suggestion with the
    reason for it in words. ZERO LLM calls; the author rules from
    evidence rather than memory."""
    from . import passes

    if prefix:
        rows = [_find_intent(db, manuscript, prefix)]
    else:
        # "No place" is `scope IS NULL` AND no ruling on record. An intent
        # the author has already declared book-wide is settled, and the
        # sitting has to be able to END — a sheet that keeps offering back
        # what was already ruled on is a sitting with no last page.
        rows = [row for row in (dict(r) for r in db.all(
            "SELECT * FROM declared_intents WHERE manuscript_id = ? "
            "AND status = 'active' AND scope IS NULL ORDER BY created_at",
            (manuscript["id"],))) if not _scope_ruled(row)]
    out = []
    for intent in rows:
        counts: dict[str, int] = {}
        # Every id, in order, duplicates kept: walking this list (not the
        # distinct set) preserves the multiplicity and first-seen order the
        # per-id lookup had. Locations come from one batched IN query per
        # 500 distinct ids (under SQLite's bound-variable limit).
        tids = [tid for episode in db.all(
                    "SELECT transition_ids FROM editorial_episodes "
                    "WHERE intent_id = ?", (intent["id"],))
                for tid in loads(episode["transition_ids"], [])]
        distinct = list(dict.fromkeys(tids))
        locations: dict = {}
        for start in range(0, len(distinct), 500):
            chunk = distinct[start:start + 500]
            for row in db.all(
                    "SELECT id, location FROM editorial_transitions "
                    f"WHERE id IN ({', '.join('?' * len(chunk))})",
                    tuple(chunk)):
                locations[row["id"]] = row["location"]
        for tid in tids:
            if tid in locations:
                file = locations[tid].split("#", 1)[0]
                counts[file] = counts.get(file, 0) + 1
        writeups = [{"id": w["id"], "file": w["file"], "status": w["status"]}
                    for w in db.all(
                        "SELECT * FROM writeups WHERE manuscript_id = ? "
                        "AND intent_id = ? ORDER BY created_at",
                        (manuscript["id"], intent["id"]))]
        files = sorted(counts, key=lambda f: (-counts[f], f))
        total = sum(counts.values())
        if len(files) == 1:
            suggested = {"tier": "file", "scope": files[0],
                         "why": f"every change under it — {total} of them — "
                                f"landed in {files[0]}"}
        elif len(files) > 1:
            chains = [set(passes.toc_ancestors(manuscript, f)) for f in files]
            common = set.intersection(*chains) if chains else set()
            nearest = None
            for candidate in passes.toc_ancestors(manuscript, files[0]):
                if candidate in common:
                    nearest = candidate
                    break
            if nearest:
                suggested = {"tier": "chapter", "scope": nearest,
                             "why": f"{len(files)} essays, all under "
                                    f"{nearest}"}
            else:
                suggested = {"tier": "manuscript", "scope": None,
                             "why": "changes across the book, with no one "
                                    "part holding them"}
        else:
            suggested = {"tier": "manuscript", "scope": None,
                         "why": "no recorded work yet — your call"}
        source = db.one("SELECT * FROM sources WHERE id = ?",
                        (intent["source_id"],))
        out.append({
            "id": intent["id"], "statement": intent["statement"],
            "created_at": intent["created_at"],
            "source": dict(source)["kind"] if source else None,
            "files": [{"file": f, "transitions": counts[f]} for f in files],
            "writeups": writeups, "suggested": suggested})
    return out


def list_intents(db: Database, manuscript: dict) -> list[dict]:
    return [dict(r) for r in db.all(
        "SELECT * FROM declared_intents WHERE manuscript_id = ? ORDER BY created_at",
        (manuscript["id"],),
    )]


# ------------------------------------------------------- guidance / review

def guide(db: Database, manuscript: dict, session: dict,
          llm: LLMClient | None = None, config: dict | None = None) -> dict:
    caught_up = _catch_up(db, manuscript, config) if config is not None else None
    notes = intent_coverage_notes(db, manuscript)
    rows = generate_guidance(db, manuscript, session, llm=llm)
    result = {
        "notes": notes,
        "abstained": rows[0]["kind"] == "abstention",
        "suggestions": [dict(r) for r in rows],
    }
    if caught_up:
        result["caught_up"] = caught_up
    return result


def review(db: Database, manuscript: dict, session: dict, index: int,
           decision: str, explanation: str | None,
           llm: LLMClient | None = None,
           kinds: tuple[str, ...] | None = None) -> dict:
    if decision not in ("accepted", "rejected", "modified", "deferred"):
        raise ValueError(f"unknown decision '{decision}'")
    # Kind-scoped batches: guidance kinds by default; 'beat' rows from the
    # write loop and 'lens' findings live in this table too, each reviewed
    # through their own surface — an interleaved batch of another kind
    # must not hijack "the latest batch".
    kinds = kinds or GUIDANCE_KINDS
    kinds_sql = ", ".join("?" for _ in kinds)
    if isinstance(index, str) and index.startswith("gd-"):
        # A finding named by its id (or an unambiguous prefix): the way
        # to reach any open lens finding after a sweep has left several
        # batches behind the "latest" one (lens-architecture design §6).
        hits = db.all(
            f"SELECT * FROM guidance_history WHERE manuscript_id = ? "
            f"AND kind IN ({kinds_sql}) AND id LIKE ?",
            (manuscript["id"], *kinds, index + "%"))
        if len(hits) != 1:
            raise LookupError(f"'{index}' matches {len(hits)} finding(s)")
        guidance = hits[0]
        if guidance["state"] != "proposed":
            raise ValueError(f"finding {index} was already reviewed "
                             f"({guidance['state']})")
        episode = db.one(
            "SELECT * FROM editorial_episodes WHERE session_id = ? "
            "AND status = 'open' ORDER BY created_at DESC LIMIT 1",
            (session["id"],))
        result = bel.record_review(
            db, manuscript["id"], dict(guidance), decision, explanation,
            episode["id"] if episode else None, llm=llm)
        return {"guidance": dict(guidance), **result}
    latest_batch = db.one(
        f"SELECT batch_id FROM guidance_history WHERE session_id = ? "
        f"AND kind IN ({kinds_sql}) "
        f"ORDER BY created_at DESC LIMIT 1",
        (session["id"], *kinds),
    )
    if not latest_batch:
        raise LookupError(
            "no lens findings in this session — run a lens first"
            if kinds == ("lens",) else
            "no guidance generated in this session — run guide first")
    guidance = db.one(
        "SELECT * FROM guidance_history WHERE batch_id = ? AND batch_index = ?",
        (latest_batch["batch_id"], index),
    )
    if not guidance:
        abstained = db.one(
            "SELECT id FROM guidance_history WHERE batch_id = ? AND kind = 'abstention'",
            (latest_batch["batch_id"],),
        )
        if abstained:
            raise LookupError("the latest output was an abstention; nothing to review")
        raise LookupError(f"no suggestion [{index}] in the latest batch")
    if guidance["state"] != "proposed":
        raise ValueError(f"suggestion [{index}] was already reviewed ({guidance['state']})")
    episode = db.one(
        "SELECT * FROM editorial_episodes WHERE session_id = ? AND status = 'open' "
        "ORDER BY created_at DESC LIMIT 1",
        (session["id"],),
    )
    result = bel.record_review(
        db, manuscript["id"], dict(guidance), decision, explanation,
        episode["id"] if episode else None, llm=llm,
    )
    return {"guidance": dict(guidance), **result}


# ------------------------------------------------------------- write loop
#
# The beat-by-beat co-writing loop (docs/autoregressive-writing-design.md).
# The author's collaborator (the skill) drafts; these verbs are the
# deterministic state machine and evidence channel: beat proposals are
# guidance_history rows (kind='beat', batch_id=writeup id, batch_index=the
# beat's stable n) so verdicts flow through record_review — evidence,
# belief reinforcement, and explanation-seeding — unchanged.

BEAT_KIND = "beat"


# The modeled-rewrite digest (UC-B, design §13.2): the four lists it may
# carry, mapped to each list's own required text field. The digest is
# METADATA, never a guidance kind — it is proposed by nobody, reviewed by
# nobody, superseded by nobody, so GUIDANCE_KINDS stays untouched.
DIGEST_LISTS = {"points": "claim", "examples": "example",
                "references": "reference", "inconsistencies": "note"}
# Provenance the verb writes and the skill may not forge. Accepted at the
# top level (a re-submitted digest carries them) and always overwritten.
DIGEST_PROVENANCE = ("source_version_id", "source_file", "recorded_at",
                     "point_count")
DIGEST_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,32}$")

# Two values only. A third ("moved", "deferred") is where enum-shaped
# schemas rot; the nuance belongs in the free-text reason, which is what
# the "What Was Removed and Why" section quotes anyway.
DISPOSITIONS = ("kept", "removed")


def _resolve_or_new(manuscript: dict, query: str, new: bool) -> str:
    """`_resolve_relpath`, except that `--new` targets a file that does
    NOT exist yet (design §13.1).

    `docs._match` resolves by exact relpath else unique case-insensitive
    substring — deliberately forgiving. If an unmatched name silently
    meant "create it", every typo would become a new essay file plus an
    active writeup plus a placement decision. So creation is explicit,
    and a name that already resolves is refused rather than rewritten.
    No disk write happens here."""
    from .docs import doc_filename

    if not new:
        return _resolve_relpath(manuscript, query)
    try:
        rel = _resolve_relpath(manuscript, query)
    except LookupError:
        # No single existing file answers to this name — which is exactly
        # what --new asserts. The name is normalized the way `doc add`
        # normalizes it, so a file the loop creates is named like a file
        # the author creates.
        rel = doc_filename(query)
        if (Path(manuscript["path"]) / rel).exists():
            raise ValueError(
                f"{rel} already exists — drop --new to rewrite it "
                f"(fresh mode truncates and rebuilds, §9.4).") from None
        return rel
    raise ValueError(f"{rel} already exists — drop --new to rewrite it "
                     f"(fresh mode truncates and rebuilds, §9.4).")


def _touched(db: Database, row: dict) -> dict:
    """Record the touching chat on the writeup and return the POST-touch
    row. Both halves are load-bearing.

    Every one of `_writeup`'s ten callers does
    `meta = loads(writeup["metadata"], {})` after `_writeup` returns, and
    later dumps that dict back with `db.update`. If the touch ran after
    the caller's load — or if we handed back the pre-touch row — the
    caller's stale `meta` would silently clobber the clients list on its
    next write. Touching first, and re-reading, makes the existing
    read-modify-write sequence correct with no edits to any of the ten
    verbs."""
    clients.touch(db, "writeups", row, verb=clients.current_verb())
    fresh = db.one("SELECT * FROM writeups WHERE id = ?", (row["id"],))
    return dict(fresh) if fresh is not None else row


def _writeup(db: Database, manuscript: dict, prefix: str | None = None) -> dict:
    """The active writeup — matched by id prefix, or by FILE NAME.

    Two writeups at once is now an ordinary way to work (design §14), and
    it makes `--writeup` a constant companion. The author knows which
    essay they mean; asking them to go and fetch an opaque `wu-…` id to
    say so is friction for nothing. So the disambiguator also accepts the
    file: exact relpath first, then a unique case-insensitive substring —
    the same forgiveness `docs._match` gives every other file argument.

    Id matching is tried FIRST and unchanged, so nothing that worked
    before resolves differently now. Ambiguity is still refused rather
    than guessed at, in both directions, and an id-shaped miss still
    reports itself as one."""
    if prefix:
        rows = db.all(
            "SELECT * FROM writeups WHERE manuscript_id = ? AND id LIKE ?",
            (manuscript["id"], f"%{prefix}%"),
        )
        if len(rows) > 1:
            raise LookupError(f"'{prefix}' is ambiguous ({len(rows)} writeups)")
        if rows:
            return _touched(db, dict(rows[0]))
        # Not an id. Try it as the essay's name, ACTIVE writeups first —
        # a finished writeup on the same file must not shadow the open
        # one the author is obviously talking about.
        by_file = db.all(
            "SELECT * FROM writeups WHERE manuscript_id = ? "
            "ORDER BY (status = 'active') DESC, created_at DESC",
            (manuscript["id"],))
        exact = [r for r in by_file if r["file"] == prefix]
        hits = exact or [r for r in by_file
                         if prefix.lower() in r["file"].lower()]
        if not hits:
            raise LookupError(
                f"no writeup matching '{prefix}' — it is neither a writeup "
                f"id prefix nor the name of a file with a writeup on it "
                f"(open ones: "
                f"{', '.join(r['file'] for r in by_file if r['status'] == 'active') or 'none'})")
        names = {r["file"] for r in hits}
        if len(names) > 1:
            raise LookupError(
                f"'{prefix}' is ambiguous — it matches "
                f"{', '.join(sorted(names))}; name the file exactly, or "
                f"pass the writeup id")
        return _touched(db, dict(hits[0]))
    rows = db.all(
        "SELECT * FROM writeups WHERE manuscript_id = ? AND status = 'active'",
        (manuscript["id"],),
    )
    if not rows:
        raise LookupError("no active writeup — start one: write start <file> --intent <id>")
    if len(rows) > 1:
        files = ", ".join(r["file"] for r in rows)
        raise LookupError(
            f"multiple active writeups ({files}) — pass --writeup with the "
            f"file name (e.g. --writeup {rows[0]['file']}) or a writeup id")
    return _touched(db, dict(rows[0]))


def _checkout_gate(db: Database, manuscript: dict, relpath: str) -> None:
    """The Google Doc is the working copy while a file is checked out —
    local writes during that window would be discarded by the next pull."""
    from .gdocs import doc_status

    entry = doc_status(db, manuscript).get(relpath)
    if isinstance(entry, dict) and entry.get("checked_out"):
        raise ValueError(
            f"{relpath} is checked out to Google Docs — the Doc is the "
            f"working copy. Run 'doc pull {relpath}' first."
        )


def _primary_intent_id(writeup: dict) -> str | None:
    """The intent this writeup's transitions and verdicts belong to.

    `writeups.intent_id` still holds it — the frozen member block names
    the same row — so this reads the block first (it is authoritative
    once the set is ratified) and falls back to the column, which is what
    every writeup written before the block existed carries."""
    block = loads(writeup["metadata"], {}).get("intents") or {}
    return block.get("primary") or writeup["intent_id"]


def _writeup_episode(db: Database, manuscript: dict, writeup: dict,
                     session: dict) -> dict:
    """The episode every beat of this writeup attaches to: the PRIMARY
    intent's own, resolved once per verb and handed to both `collect` and
    `record_review` so the transitions and the verdict can never land in
    two different places (design-intent-scope §1.7)."""
    intent_id = _primary_intent_id(writeup)
    if not intent_id:
        return ses.current_episode(db, manuscript["id"], session)
    return ses.episode_for_intent(db, manuscript["id"], session, intent_id)


def _current_beat(writeup: dict) -> dict:
    plan = loads(writeup["plan"], [])
    if not plan:
        raise LookupError("no ratified beat plan — set one: write plan (JSON on stdin)")
    if writeup["cursor"] >= len(plan):
        raise LookupError("all planned beats are done — write complete (or "
                          "extend the plan: write plan --replace)")
    return plan[writeup["cursor"]]


def _beat_proposal(db: Database, writeup: dict, n: int):
    return db.one(
        "SELECT * FROM guidance_history WHERE batch_id = ? AND batch_index = ? "
        "AND state = 'proposed' ORDER BY created_at DESC LIMIT 1",
        (writeup["id"], n),
    )


def _beat_tallies(db: Database, writeup: dict) -> dict:
    rows = db.all(
        "SELECT state, COUNT(*) AS n FROM guidance_history "
        "WHERE batch_id = ? GROUP BY state",
        (writeup["id"],),
    )
    return {r["state"]: r["n"] for r in rows}


def _resolve_placement(manuscript: dict, after: str | None) -> str | None:
    """The `--after` argument as a placement for summaries.before_after:
    the sentinel passes through, anything else resolves to a real
    manuscript-relative path so the author can type a fragment."""
    from . import summaries as sums

    if not after or after == sums.PLACEMENT_START:
        return after or None
    return _resolve_relpath(manuscript, after)


def _style_candidates(db: Database, manuscript_id: str,
                      placement: str | None) -> str:
    """The tail of the missing-`--style` refusal: the guide names on
    record, and — when the placement anchor has one attached — the guide
    that anchor uses, which is almost always the answer. Read-only and
    best-effort; a refusal must never fail while composing its own
    message."""
    from . import summaries as sums

    guides = [row["name"] for row in db.all(
        "SELECT name FROM style_guides WHERE manuscript_id = ? ORDER BY name",
        (manuscript_id,))]
    if not guides:
        return ("\n  No style guides exist yet — define one first: "
                "style guide <name>.")
    parts = ["\n  Guides on record: "
             + ", ".join(f"'{name}'" for name in guides) + "."]
    if placement and placement != sums.PLACEMENT_START:
        anchor = db.one(
            "SELECT sg.name AS name FROM style_attachments sa "
            "JOIN style_guides sg ON sg.id = sa.guide_id "
            "WHERE sa.manuscript_id = ? AND sa.file = ?",
            (manuscript_id, placement))
        if anchor:
            parts.append(f"\n  {placement} uses '{anchor['name']}' — "
                         f"likely the one you want.")
    return "".join(parts)


# --------------------------------------------- scope-derived intent sets
#
# A rewrite serves every ACTIVE intent whose scope covers the essay
# (design-intent-scope). There is no group entity — the scope tier IS the
# group — and no schema change: membership lives in
# `writeups.metadata.intents`, on the dedup-append idiom
# `metadata.drafting_models` and `metadata.clients` already use.
#
# The member record freezes `statement`, `scope` and `tier` rather than
# joining them at read time. `declared_intents.scope` is mutable now, and
# a live join would let a re-scope in another chat silently change block
# A between beat n and beat n+1 — design F4's silent cache invalidator
# arriving by a new road. Freezing also makes the record history-safe: a
# re-scope after ratification cannot retro-narrate what a finished
# writeup was serving.

# Above this many manuscript-wide intents in one derived set, `write
# start` says so. They are unscoped, not book-wide by decision, and every
# one of them will ride along with every writeup until the author's scope
# triage. A warning, never a gate: they may want to write today.
MANY_MANUSCRIPT_WIDE = 5


def _intent_block(writeup: dict) -> dict:
    """The stored membership block, or {} for a writeup that predates it."""
    return loads(writeup["metadata"], {}).get("intents") or {}


def _member_record(manuscript: dict, relpath: str, intent: dict,
                   role: str = "secondary") -> dict:
    from . import passes

    tier = passes.scope_tier(manuscript, relpath, intent["scope"])
    return {"id": intent["id"], "tier": tier or "outside",
            "scope": intent["scope"], "statement": intent["statement"],
            "role": role}


def _member_order(manuscript: dict, relpath: str, member: dict) -> tuple:
    from . import passes

    return (passes.scope_specificity(manuscript, relpath, member["scope"]),
            member["id"])


def _pick_primary(manuscript: dict, relpath: str,
                  members: list[dict]) -> tuple[str | None, list[str]]:
    """The most specific member wins — file over chapter over manuscript,
    and within chapter the NEAREST toc ancestor. More than one candidate
    at the winning tier is a tie the machine must not break: oldest-first
    ("the standing goal") and newest-first ("the one they are working on
    now") are both plausible, which is the proof (§1.7). Returns
    (primary or None, the candidates)."""
    if not members:
        return None, []
    ranked = [(_member_order(manuscript, relpath, m)[0], m["id"])
              for m in members]
    best = min(rank for rank, _ in ranked)
    candidates = sorted(mid for rank, mid in ranked if rank == best)
    return (candidates[0] if len(candidates) == 1 else None), candidates


def _with_roles(members: list[dict], primary: str | None) -> list[dict]:
    return [{**m, "role": "primary" if m["id"] == primary else "secondary"}
            for m in members]


def _new_intent_block(manuscript: dict, relpath: str, members: list[dict],
                      manual: bool) -> dict:
    primary, candidates = _pick_primary(manuscript, relpath, members)
    members = _with_roles(members, primary)
    return {"state": "proposed", "manual": bool(manual), "primary": primary,
            "members": members, "derived": [m["id"] for m in members],
            "adds": [], "removes": [], "deferred": {}, "ignored": [],
            "frozen_at": None, "tied": [] if primary else candidates}


def _store_intent_block(db: Database, writeup: dict, block: dict) -> None:
    """Read-modify-write on the FRESH row. `_writeup` has already run
    `_touched`, so `metadata.clients` is on the row this reloads
    (`_touched`'s docstring, above) and nothing here can clobber it."""
    row = db.one("SELECT metadata FROM writeups WHERE id = ?",
                 (writeup["id"],))
    meta = loads(row["metadata"] if row else writeup["metadata"], {})
    meta["intents"] = block
    db.update("writeups", writeup["id"], {"metadata": json.dumps(meta)})


def _members_view(block: dict) -> list[dict]:
    """Members in render order: primary first, then tier rank, then id.
    One ordering, spelled once, for the CLI and for block A.

    Takes the stored block and nothing else — no manuscript, no file, no
    `db`. The order must be a pure function of what was ratified, for
    exactly the reason the member record freezes its fields."""
    from .passes import INTENT_TIER_RANK, UNKNOWN_TIER_RANK

    members = block.get("members") or []
    return sorted(members,
                  key=lambda m: (0 if m.get("role") == "primary" else 1,
                                 INTENT_TIER_RANK.get(m["tier"],
                                                      UNKNOWN_TIER_RANK),
                                 m["id"]))


def _resolve_member_prefix(block: dict, prefix: str) -> str | None:
    hits = [m["id"] for m in block.get("members") or [] if prefix in m["id"]]
    if len(hits) == 1:
        return hits[0]
    if len(hits) > 1:
        raise LookupError(f"'{prefix}' is ambiguous ({len(hits)} members)")
    return None


def write_start(db: Database, manuscript: dict, config: dict,
                file: str, intent_prefix: str | Sequence[str] | None = None,
                after: str | None = None, brief: str | None = None,
                new: bool = False, style: str | None = None) -> dict:
    """Initiate a fresh-drafting writeup: gate, pin the current version as
    raw material, truncate the file, and collect the honest 'removed'
    transition. The old text is never at risk — it lives in the pinned
    version and restores on abandon.

    With `new` the target does not exist yet (UC-A, design §13.1): the
    file is created empty and `style` is attached to it — AFTER every
    gate has passed, because a blocked start must leave the disk exactly
    as it was (RISK K1). The pinned version therefore does not contain
    the file at all, which is what makes `write abandon`'s restore target
    (nonexistence) honest.

    `brief` is the author's one paragraph. Required with `new`: a
    brand-new file has no pinned raw material, so the brief is the only
    essay-specific grounding the beats have.

    `intent_prefix` is now zero, one, or many. With none, the intent set
    is DERIVED from the scopes covering this essay and persisted as
    PROPOSED, to be frozen at `write plan`. With one or more, derivation
    is skipped entirely and the FIRST flag is the primary — so the
    single-flag command that existed before this design produces
    bit-for-bit the same writeup row."""
    from . import styles as st

    mid = manuscript["id"]
    relpath = _resolve_or_new(manuscript, file, new)
    placement = _resolve_placement(manuscript, after)
    brief = (brief or "").strip()
    if style and not new:
        raise ValueError(
            f"--style is only for --new; an existing file's guide is "
            f"attached with 'style attach {relpath} {style}'.")
    prefixes = ([intent_prefix] if isinstance(intent_prefix, str)
                else list(intent_prefix or []))
    # Named intents resolve HERE, at the head of the gate parade, exactly
    # where the single `--intent` always did: an author who names a dead
    # intent must still learn that first, not after four other refusals
    # (design §5.5, MT-5).
    named = []
    for prefix in prefixes:
        intent = _find_intent(db, manuscript, prefix)
        if intent["status"] != "active":
            raise ValueError(f"intent {intent['id']} is {intent['status']}, not active")
        if intent["id"] not in {i["id"] for i in named}:
            named.append(intent)
    guide = None
    if new:
        # `style attach` cannot run first for a file that does not exist:
        # attach_style -> _validate_file checks the name against disk, and
        # that integrity rule is not weakened here. So the guide is named
        # at start and validated before anything is created.
        if not style:
            # Enrich the message; never silently default. The guide IS
            # the drafting law, so attaching it stays the author's
            # explicit act — but the refusal can at least stop sending
            # them away to `style guides` mid-flow (usability-analysis
            # §2.2): name the guides on record, and the anchor's own
            # guide as the likely choice.
            raise ValueError(
                f"{relpath} has no attached style guide — the effective "
                f"guide is the drafting law. With --new, name it: "
                f"--style <guide>."
                + _style_candidates(db, mid, placement))
        guide = st.get_guide(db, mid, style)
        if not guide:
            raise LookupError(f"no style guide named '{style}'")
    else:
        attachment = db.one(
            "SELECT * FROM style_attachments WHERE manuscript_id = ? AND file = ?",
            (mid, relpath),
        )
        if not attachment:
            raise ValueError(
                f"{relpath} has no attached style guide — the effective guide is "
                f"the drafting law. Attach one first: style attach {relpath} <guide>."
            )
    _checkout_gate(db, manuscript, relpath)
    existing = db.one(
        "SELECT * FROM writeups WHERE manuscript_id = ? AND file = ? "
        "AND status = 'active'",
        (mid, relpath),
    )
    if existing:
        raise ValueError(f"writeup {existing['id']} is already active on {relpath}")
    if new and not placement:
        # A file that does not exist is not in toc.toml, so once created it
        # is UNLISTED and summaries.before_after would refuse it — but with
        # a message advising a toc.toml entry for a file that is not on
        # disk. Say the true thing instead, and say it BEFORE the file is
        # created (RISK K1).
        from . import summaries as _sums

        raise ValueError(
            f"{relpath} does not exist yet, so it has no place in the "
            f"reading order — say where it goes: --after <file it follows> "
            f"| --after {_sums.PLACEMENT_START}.")
    if new and not brief:
        # LAST of the flag gates, deliberately. Every other refusal names a
        # flag the author can add to the command they just typed; this one
        # asks them to go and compose a paragraph. A gate parade typed at a
        # terminal has no stdin at all, so checking the brief first would
        # mask the placement and style refusals behind "give me a brief"
        # and the author would discover them one round trip at a time
        # (design §5.5, MT-5). Still before the pin: nothing has been
        # written yet, so K1 is untouched by the move.
        raise ValueError(
            "write start --new requires the one-paragraph brief on stdin — "
            "it is the only essay-specific ground a new file has "
            "(design §13.1).")
    # The summary freshness gate (design §12.4 item 2), on the same
    # predicate the critique pass uses: the before/after summaries ARE the
    # drafting context now, so a missing or stale one is a lie about the
    # text here exactly as it is there — and, as there, no --force. It runs
    # LAST among the gates but still before the pin/truncate/collect
    # sequence: a blocked start must leave the file untouched.
    from . import passes
    from . import summaries as _sums

    # ONE capture for this invocation, shared by the gate below and by
    # the drafting context printed at the end. Two reads would leave a
    # window in which a parallel session truncates a neighbour AFTER the
    # gate approved it and BEFORE the context was assembled from it — and
    # the author would then be handed, as approved context, exactly the
    # text the gate exists to refuse. The target file itself never
    # appears in its own context, so the truncation this verb is about to
    # perform does not make the capture stale.
    capture = _sums.capture(db, manuscript)
    ready = passes.summaries_ready(db, manuscript, relpath,
                                   placement=placement, capture=capture)
    if not ready["ok"]:
        raise ValueError(passes.summaries_message(ready, "drafting pass"))

    # Derivation, LAST among the gates and still before the pin/truncate/
    # collect sequence (RISK K1). It can refuse — an essay no active
    # intent covers is a writeup with no goal — and a refusal here must
    # leave the disk exactly as it was.
    if named:
        members = [_member_record(manuscript, relpath, i) for i in named]
        block = _new_intent_block(manuscript, relpath, members, manual=True)
        # The author's FIRST flag is the primary, whatever the tiers say.
        # They just reached for it by name; the machine does not overrule
        # that with a specificity rule.
        block["primary"] = named[0]["id"]
        block["tied"] = []
        block["members"] = _with_roles(block["members"], block["primary"])
        outside = [m for m in block["members"] if m["tier"] == "outside"]
    else:
        members = sorted(
            (_member_record(manuscript, relpath, i)
             for i in passes.intents_in_scope(db, manuscript, relpath, "active")),
            key=lambda m: _member_order(manuscript, relpath, m))
        if not members:
            raise ValueError(
                f"no active intent covers {relpath}, so this rewrite would "
                f"have no goal. Declare one for it — "
                f"'intent declare \"<what this rewrite is for>\" --scope "
                f"{relpath}' — or place an existing one: "
                f"'intent scope <id> --scope {relpath}'. "
                f"To reach for an intent by name instead: "
                f"--intent <id>.")
        block = _new_intent_block(manuscript, relpath, members, manual=False)
        outside = []
    primary_id = block["primary"] or (block["tied"][0] if block["tied"]
                                      else block["members"][0]["id"])
    # `writeups.intent_id` keeps holding the primary (no schema change).
    # While a tie is unsettled it holds the lowest-id candidate as a
    # placeholder — no beat can be accepted before `write plan`, and
    # `write plan` refuses until the author settles it, so nothing is
    # ever attributed to the placeholder.
    intent = next((i for i in named if i["id"] == primary_id), None) \
        or _find_intent(db, manuscript, primary_id)
    manuscript_wide = [m for m in block["members"] if m["tier"] == "manuscript"]
    proposed_in_scope = passes.intents_in_scope(db, manuscript, relpath,
                                                "proposed")

    session, _ = ensure_session(db, manuscript)
    # Two collects, and they are NOT the same kind of act.
    #
    # The FIRST captures whatever the author typed and never collected
    # before this verb ran, so the pinned source version is complete. That
    # work PREDATES the writeup: it was done under whatever the session
    # was already doing, and filing it against a goal declared a moment
    # later would be back-dating. It stays ambient, deliberately.
    collect(db, manuscript, config, source="write-start")
    source = revisions.latest_version(db, mid)
    if source is None:
        raise LookupError("no collected version to pin — is the manuscript empty?")
    # Create (--new) or truncate. Either way the file's pre-writeup state
    # is already inside the pinned version above.
    #
    # A truncation leaves the PLACEHOLDER, so another session reading this
    # file mid-rewrite finds an explanation rather than a blank essay
    # (design §14.3). A creation leaves it empty: the placeholder marks a
    # truncation, `--new` truncates nothing, its restore target is
    # nonexistence, and a created file's empty window is deliberately
    # structurally invisible (K6). Other sessions see a created file
    # through its `writeups` row instead, as the `unwritten` state.
    #
    # RISK K1: same statement, same position — after the last refusal.
    (Path(manuscript["path"]) / relpath).write_text(
        "" if new else PLACEHOLDER, encoding="utf-8")
    if new:
        attach_style(db, manuscript, relpath, guide["name"])
    # The SECOND collect records the TRUNCATION — this writeup's own first
    # act, and the largest single transition it will ever produce. It is
    # filed against the primary exactly as every beat is.
    #
    # ONLY when the primary is settled. While a tie is unsettled there is
    # no primary yet: `writeups.intent_id` below holds the lowest-id
    # candidate as a placeholder, and real work must never be attributed
    # to a candidate the author has not chosen. So the truncation stays
    # ambient in that case — the same refuse-to-guess doctrine the
    # tiebreak itself rests on, applied to the episode rather than to the
    # column. `write plan` is what resolves it, and every act after that
    # point is routed.
    collect(db, manuscript, config, source="write-start",
            episode=(ses.episode_for_intent(db, mid, session, block["primary"])
                     if block["primary"] else None))

    row = ko_fields("wu")
    row.update(
        manuscript_id=mid, intent_id=intent["id"], file=relpath, mode="fresh",
        status="active", source_version_id=source["id"], plan="[]",
        cursor=0, learnings="[]",
        metadata=json.dumps({"next_n": 1, "placement": placement,
                             "created_file": bool(new),
                             "brief": brief or None,
                             "intents": block}),
    )
    db.insert("writeups", row)
    source_text = revisions.file_at(db, source["id"], relpath) or ""
    # Q3: a `--new` file has no toc entry yet, so `scope_chain` is
    # [file, None] and no chapter-scoped intent can be derived. Say so
    # at the start rather than letting the author discover the absence.
    unplaced = bool(new) and not named
    return {"writeup": row, "intent": intent,
            "intents": block,
            "intents_view": _members_view(block),
            "manuscript_wide": len(manuscript_wide),
            "many_manuscript_wide": len(manuscript_wide) >= MANY_MANUSCRIPT_WIDE,
            "outside_scope": [m["id"] for m in outside],
            "proposed_in_scope": proposed_in_scope,
            "chapter_undecidable": unplaced,
            "source_version_no": source["version_no"],
            "source_chars": len(source_text),
            "created": bool(new), "brief": brief or None,
            "style": guide["name"] if guide else None,
            "drafting_context": drafting_context_for_writeup(db, manuscript, row,
                                                              capture=capture)}


def write_intents(db: Database, manuscript: dict,
                  add: Sequence[str] = (), remove: Sequence[str] = (),
                  primary: str | None = None, defer: str | None = None,
                  ignore: Sequence[str] = (), reason: str | None = None,
                  prefix: str | None = None) -> dict:
    """Adjust the writeup's intent membership. One verb, five
    adjustments, each with its own window (design-intent-scope §1.5).

    PROPOSED is the editable state: --add, --remove and --primary all
    work. FROZEN is a ratification, so it is narrower — --add stays legal
    as an explicit JOIN (it re-bills the cached prefix once, because
    block A changed), --remove is refused in favour of --defer (removing
    a ratified member would make the completion report a fiction), and
    --primary is legal only while `cursor == 0`, since re-pointing after
    the first accepted beat would split one writeup's transitions across
    two episodes — the exact fan-out the design forbids, arriving through
    the back door."""
    writeup = _writeup(db, manuscript, prefix)
    if writeup["status"] != "active":
        raise ValueError(f"writeup {writeup['id']} is {writeup['status']}")
    block = _intent_block(writeup)
    if not block:
        raise ValueError(
            f"writeup {writeup['id']} predates scope-derived intents and "
            f"carries no member set — it serves {writeup['intent_id'][:11]} "
            f"alone.")
    if not (add or remove or primary or defer or ignore):
        return {"writeup_id": writeup["id"], "intents": block,
                "intents_view": _members_view(block),
                "changed": []}
    frozen = block.get("state") == "frozen"
    relpath = writeup["file"]
    changed: list[str] = []

    for target in remove:
        member_id = _resolve_member_prefix(block, target)
        if member_id is None:
            raise LookupError(f"'{target}' is not a member of this writeup")
        if frozen:
            raise ValueError(
                f"the intent set was ratified at 'write plan'; removing "
                f"{member_id[:11]} now would make the completion report a "
                f"fiction. Record what actually happened instead: "
                f"'write intents --defer {member_id[:11]} --reason \"<why>\"'.")
        if member_id == block.get("primary"):
            # Legal while proposed: nothing has been attributed yet. The
            # primary is simply re-derived below, and a fresh tie there
            # is refused at the plan like any other.
            block["primary"] = None
        block["members"] = [m for m in block["members"] if m["id"] != member_id]
        block.setdefault("removes", []).append(
            {"id": member_id, "at": now_iso()})
        changed.append(f"removed {member_id[:11]}")

    for target in add:
        if _resolve_member_prefix(block, target):
            raise ValueError(f"'{target}' is already a member")
        intent = _find_intent(db, manuscript, target)
        if intent["status"] != "active":
            raise ValueError(
                f"intent {intent['id']} is {intent['status']}, not active")
        block["members"].append(_member_record(manuscript, relpath, intent))
        entry = {"id": intent["id"], "at": now_iso()}
        if frozen:
            entry["beat"] = writeup["cursor"]
        block.setdefault("adds", []).append(entry)
        block["ignored"] = [i for i in block.get("ignored") or []
                            if i != intent["id"]]
        changed.append(f"added {intent['id'][:11]}")

    if primary:
        member_id = _resolve_member_prefix(block, primary)
        if member_id is None:
            raise LookupError(
                f"'{primary}' is not a member of this writeup — join it "
                f"first: 'write intents --add {primary}'")
        if frozen and writeup["cursor"] > 0:
            raise ValueError(
                f"beat {writeup['cursor']} is already accepted and its "
                f"transitions are recorded against "
                f"{block['primary'][:11]}'s episode. Re-pointing the "
                f"primary now would split one writeup's transitions across "
                f"two episodes — one authorial act mined twice. The exit is "
                f"'write abandon' (it restores the pinned source version).")
        block["primary"] = member_id
        block["tied"] = []
        changed.append(f"primary {member_id[:11]}")

    if defer:
        if not frozen:
            raise ValueError(
                "--defer records a disposition on a RATIFIED set; while the "
                "set is still proposed the honest adjustment is "
                "'write intents --remove <id>'.")
        if not (reason or "").strip():
            raise ValueError(
                "--reason is required with --defer: an unexplained deferral "
                "teaches nothing (the same ground as 'write reject --reason').")
        member_id = _resolve_member_prefix(block, defer)
        if member_id is None:
            raise LookupError(f"'{defer}' is not a member of this writeup")
        if member_id == block.get("primary"):
            raise ValueError(
                f"{member_id[:11]} is the primary — it owns the attribution "
                f"for every beat already accepted, so it cannot be deferred.")
        block.setdefault("deferred", {})[member_id] = {
            "reason": reason.strip(), "at": now_iso(),
            "beat": writeup["cursor"]}
        changed.append(f"deferred {member_id[:11]}")

    for target in ignore:
        if _resolve_member_prefix(block, target):
            raise ValueError(
                f"'{target}' is already a member — --ignore is for an intent "
                f"that has come into scope and has NOT joined.")
        intent = _find_intent(db, manuscript, target)
        ignored = block.setdefault("ignored", [])
        if intent["id"] not in ignored:
            ignored.append(intent["id"])
        changed.append(f"ignored {intent['id'][:11]}")

    block["members"] = _with_roles(block["members"], block.get("primary"))
    if not block.get("primary") and block["members"]:
        _, candidates = _pick_primary(manuscript, relpath, block["members"])
        block["tied"] = candidates if len(candidates) > 1 else []
        if len(candidates) == 1:
            block["primary"] = candidates[0]
            block["members"] = _with_roles(block["members"], candidates[0])
    if not block["members"]:
        raise ValueError(
            "that would leave the writeup with no intent at all — a rewrite "
            "serves a goal. Add another first, or 'write abandon'.")
    _store_intent_block(db, writeup, block)
    if block.get("primary") and block["primary"] != writeup["intent_id"]:
        db.update("writeups", writeup["id"],
                  {"intent_id": block["primary"]})
    return {"writeup_id": writeup["id"], "intents": block,
            "intents_view": _members_view(block),
            "changed": changed, "state": block.get("state"),
            "rebills_prefix": bool(frozen and any(
                c.startswith("added") for c in changed))}


def _resolve_beat_tags(block: dict, beats: list) -> None:
    """A beat spec MAY name the intents it serves — prefixes, resolved to
    full ids in place and stored resolved, on the digest's `serves`
    precedent. A tag naming a non-member is refused by the same rule the
    digest's dangling cross-reference is: a dangling tag makes the
    disposition report decorative."""
    member_ids = {m["id"] for m in block.get("members") or []}
    for spec in beats:
        tags = spec.get("intents") if isinstance(spec, dict) else None
        if not tags:
            continue
        if not isinstance(tags, list):
            raise ValueError(
                'a beat\'s "intents" must be an array of intent id prefixes')
        resolved = []
        for tag in tags:
            hits = [i for i in member_ids if isinstance(tag, str) and tag in i]
            if len(hits) != 1:
                names = ", ".join(sorted(i[:11] for i in member_ids))
                raise ValueError(
                    f"a beat is tagged for '{tag}', which is not a member of "
                    f"this writeup — a dangling tag makes the disposition "
                    f"report decorative. Members: {names}. Join it "
                    f"('write intents --add {tag}') or drop the tag.")
            resolved.append(hits[0])
        spec["intents"] = resolved


def _freeze_intents(db: Database, manuscript: dict, writeup: dict,
                    beats: list) -> dict:
    """The ratification. `write plan` is already the author's gate
    (design §13.3), so the set rides it: three refusals, each naming the
    one command that clears it, and then the set is frozen and block A's
    INTENTS section is fixed for the rest of the writeup."""
    block = _intent_block(writeup)
    if not block:
        return {}
    # Beat tags are resolved and validated on EVERY plan, including a
    # replan of a frozen writeup: a tag left as an unresolved prefix
    # would never match a member id, and the disposition report would
    # quietly count the beat as untagged.
    _resolve_beat_tags(block, beats)
    if block.get("state") == "frozen":
        return block
    if not block.get("primary"):
        lines = []
        for member_id in block.get("tied") or []:
            member = next((m for m in block["members"]
                           if m["id"] == member_id), None)
            if member:
                lines.append(f"  [{member_id[:11]}] {member['statement']}")
        first = (block.get("tied") or [""])[0][:11]
        raise ValueError(
            "two or more intents are tied for primary and the writeup's "
            "episode hangs off it —\n" + "\n".join(lines)
            + f"\nName it, then re-run: write intents --primary {first}")
    for member in block["members"]:
        row = db.one("SELECT * FROM declared_intents WHERE id = ?",
                     (member["id"],))
        status = row["status"] if row else "gone"
        if status != "active":
            raise ValueError(
                f"member [{member['id'][:11]}] is {status}, not active — "
                f"\"{member['statement']}\". A silently changed set is not a "
                f"ratified set: drop it yourself, then re-run: "
                f"write intents --remove {member['id'][:11]}")
    block["state"] = "frozen"
    block["frozen_at"] = now_iso()
    block["members"] = _with_roles(block["members"], block["primary"])
    return block


def write_plan(db: Database, manuscript: dict, beats: list,
               prefix: str | None = None, replace: bool = False) -> dict:
    """Persist the ratified beat plan (ratification itself is
    conversational). Each spec gets a stable monotonic n, never reused, so
    replanning cannot corrupt recorded verdicts. With replace, beats before
    the cursor are kept and the remainder is replaced."""
    writeup = _writeup(db, manuscript, prefix)
    if writeup["status"] != "active":
        raise ValueError(f"writeup {writeup['id']} is {writeup['status']}")
    if not isinstance(beats, list) or not beats:
        raise ValueError("expected a non-empty JSON array of beat specs")
    plan = loads(writeup["plan"], [])
    if plan and not replace:
        raise ValueError("a plan exists — pass --replace to amend the "
                         "remaining (unwritten) beats")
    if replace:
        # Replacement beats get FRESH n's, so a draft still pending on a
        # beat about to be dropped would be orphaned: _beat_proposal
        # could never match it again, `write status` would never show it,
        # and it would count as 'proposed' in the tallies forever — while
        # the author's reason for replanning, the highest-value evidence
        # the loop can receive, went unrecorded (usability-analysis §2.7).
        # Refuse and name both exits. Deliberately NOT auto-superseded:
        # that would tidy the tally while still discarding the evidence.
        dropped = [b.get("n") for b in plan[writeup["cursor"]:]
                   if b.get("n") is not None]
        stranded = [
            row for row in db.all(
                "SELECT * FROM guidance_history WHERE batch_id = ? "
                "AND state = 'proposed'", (writeup["id"],))
            if row["batch_index"] in dropped
        ]
        if stranded:
            stranded_beats = ", ".join(
                f"n={row['batch_index']}" for row in stranded)
            raise ValueError(
                f"a draft is still awaiting your verdict on beat "
                f"{stranded_beats} — "
                f"replacing the plan would strand it as 'proposed' forever "
                f"and lose the reason you are replanning for. Settle it "
                f"first: 'write reject --reason \"<why the plan is wrong>\"' "
                f"(that reason IS the evidence for the replan), or "
                f"'write accept' to keep the draft.")
    # The intent set FREEZES here, before any plan mutation. `write plan`
    # is already the author's ratification gate (design §13.3), so the
    # set rides it and the success line prints it: ratifying the plan
    # knowingly ratifies the intents, with no second confirmation verb.
    # A replan of a frozen writeup leaves membership and frozen_at alone.
    block = _freeze_intents(db, manuscript, writeup, beats)
    meta = loads(writeup["metadata"], {})
    if block:
        meta["intents"] = block
    next_n = meta.get("next_n", 1)
    fresh = []
    for spec in beats:
        if not isinstance(spec, dict):
            raise ValueError("each beat spec must be a JSON object "
                             '(e.g. {"role": "opener", "concepts": [...], '
                             '"budget": 120, "notes": "..."})')
        beat = {k: v for k, v in spec.items() if k != "n"}
        beat["n"] = next_n
        next_n += 1
        fresh.append(beat)
    kept = plan[:writeup["cursor"]] if replace else []
    new_plan = kept + fresh
    meta["next_n"] = next_n
    # A plan change invalidates every payload assembled before it: the
    # drafter must see the specs the author actually ratified (the Sep 5
    # root cause — beats drafted from a plan written before any ruling).
    meta["seq"] = int(meta.get("seq", 0)) + 1
    db.update("writeups", writeup["id"],
              {"plan": json.dumps(new_plan), "metadata": json.dumps(meta)})
    return {"writeup_id": writeup["id"], "kept": len(kept),
            "added": len(fresh), "plan": new_plan, "cursor": writeup["cursor"],
            "intents": block,
            "intents_view": (_members_view(block)
                             if block else [])}


def _validate_digest(db: Database, manuscript: dict, payload) -> dict:
    """The modeled-rewrite digest schema (design §13.2), validated
    deterministically and ALL-OR-NOTHING (RISK K8: a digest that
    half-persists on a mid-list error leaves the accounting silently
    wrong). Returns the normalized digest — missing lists defaulted to
    [], item order and unknown ITEM-level keys preserved verbatim, since
    the skill may carry structure the CLI has no opinion about.

    Unknown TOP-LEVEL keys are refused: a typo'd "referances" must not
    silently discard the references."""
    if not isinstance(payload, dict):
        raise ValueError(
            'the digest must be a JSON object with "points" (and optionally '
            '"examples", "references", "inconsistencies")')
    unknown = sorted(k for k in payload
                     if k not in DIGEST_LISTS and k not in DIGEST_PROVENANCE)
    if unknown:
        raise ValueError(
            f"unknown top-level key(s) in the digest: {', '.join(unknown)} — "
            f"expected only: {', '.join(DIGEST_LISTS)}")

    digest: dict = {}
    owner: dict[str, str] = {}          # id -> the list it came from
    for name, field in DIGEST_LISTS.items():
        items = payload.get(name, [])
        if name == "points":
            if not isinstance(items, list) or not items:
                raise ValueError(
                    '"points" must be a non-empty array — a digest with no '
                    "points cannot account for anything")
        elif not isinstance(items, list):
            raise ValueError(f'"{name}" must be an array')
        normalized = []
        for index, item in enumerate(items):
            if not isinstance(item, dict):
                raise ValueError(f"{name}[{index}] must be a JSON object")
            item_id = item.get("id")
            if not isinstance(item_id, str) or not DIGEST_ID_RE.match(item_id):
                raise ValueError(
                    f'{name}[{index}] needs a string "id" matching '
                    f"[A-Za-z0-9_.-] and 1-32 characters long "
                    f"(got {item_id!r})")
            if item_id in owner:
                raise ValueError(
                    f"id '{item_id}' is used twice ({owner[item_id]} and "
                    f"{name}) — ids must be unique across the whole digest, "
                    f"because the removal accounting references them")
            owner[item_id] = name
            text = item.get(field)
            if not isinstance(text, str) or not text.strip():
                raise ValueError(
                    f'{name}[{index}] ({item_id}) needs a non-empty "{field}"')
            normalized.append(dict(item))
        digest[name] = normalized

    point_ids = {item["id"] for item in digest["points"]}

    def _check_refs(name: str, index: int, entry: dict, key: str) -> None:
        item_id = entry["id"]
        refs = entry.get(key)
        if refs is None:
            return
        if not isinstance(refs, list):
            raise ValueError(f'{name}[{index}] ({item_id}): "{key}" must be '
                             f"an array of point ids")
        for ref in refs:
            if not isinstance(ref, str) or ref not in owner:
                raise ValueError(
                    f"{name}[{index}] ({item_id}) references '{ref}', which "
                    f"is not in the digest — a dangling cross-reference "
                    f"makes the accounting decorative")
            if ref not in point_ids:
                raise ValueError(
                    f"{name}[{index}] ({item_id}) references '{ref}', which "
                    f"is a {owner[ref]} entry — cross-references must name "
                    f"point ids")

    for name in ("examples", "references"):
        for index, item in enumerate(digest[name]):
            _check_refs(name, index, item, "serves")
    for index, item in enumerate(digest["inconsistencies"]):
        item_id = item["id"]
        _check_refs("inconsistencies", index, item, "points")
        with_file = item.get("with")
        if not isinstance(with_file, str):
            raise ValueError(
                f'inconsistencies[{index}] ({item_id}) needs a string "with" '
                f"— the file it contradicts, or \"\" for an internal one")
        if with_file.strip():
            # A contradiction "with an essay that does not exist" is not a
            # finding, it is a typo.
            try:
                item["with"] = _resolve_relpath(manuscript, with_file)
            except LookupError as err:
                raise ValueError(
                    f"inconsistencies[{index}] ({item_id}): {err}") from None
    return digest


def _accounting(writeup: dict) -> dict | None:
    """kept / removed / unaccounted point ids for a writeup carrying a
    digest, or None when it carries none. Shared by write_digest --show,
    write_status and write_complete so the tally is spelled one way."""
    meta = loads(writeup["metadata"], {})
    digest = meta.get("digest")
    if not digest:
        return None
    dispositions = meta.get("dispositions") or {}
    ids = [item["id"] for item in digest.get("points", [])]
    return {
        "kept": [i for i in ids
                 if (dispositions.get(i) or {}).get("disposition") == "kept"],
        "removed": [i for i in ids
                    if (dispositions.get(i) or {}).get("disposition") == "removed"],
        "unaccounted": [i for i in ids if i not in dispositions],
        "point_count": len(ids),
        "claims": {item["id"]: item["claim"]
                   for item in digest.get("points", [])},
    }


def _validate_dispositions(writeup: dict, digest: dict, payload) -> dict:
    """Per-point dispositions (design §13.2). `removed` requires a reason
    for the same reason `write reject` does: an unexplained removal
    teaches nothing and cannot be written up."""
    if not isinstance(payload, dict) or not payload:
        raise ValueError(
            'expected a JSON object of {"<point id>": {"disposition": '
            '"kept"|"removed", "reason": "…", "beat": n}}')
    point_ids = {item["id"] for item in digest.get("points", [])}
    other_ids = {item["id"] for name in ("examples", "references",
                                         "inconsistencies")
                 for item in digest.get(name, [])}
    plan_ns = {beat.get("n") for beat in loads(writeup["plan"], [])}
    clean: dict = {}
    for point_id, record in payload.items():
        if point_id not in point_ids:
            if point_id in other_ids:
                raise ValueError(
                    f"'{point_id}' is not a point id — dispositions account "
                    f"for points only")
            raise ValueError(f"'{point_id}' is not a point in the stored "
                             f"digest")
        if not isinstance(record, dict):
            raise ValueError(f"{point_id}: expected an object with "
                             f'"disposition"')
        disposition = record.get("disposition")
        if disposition not in DISPOSITIONS:
            raise ValueError(
                f"{point_id}: disposition must be one of "
                f"{', '.join(DISPOSITIONS)} (got {disposition!r})")
        reason = record.get("reason")
        reason = reason.strip() if isinstance(reason, str) else ""
        if disposition == "removed" and not reason:
            raise ValueError(
                f"{point_id}: a removal needs a reason — an unexplained "
                f"removal teaches nothing and cannot be written up in "
                f"'What Was Removed and Why'")
        entry = {"disposition": disposition}
        if reason:
            entry["reason"] = reason
        beat = record.get("beat")
        if beat is not None:
            if isinstance(beat, bool) or not isinstance(beat, int) \
                    or beat not in plan_ns:
                raise ValueError(
                    f"{point_id}: beat {beat!r} is not an n in this "
                    f"writeup's plan")
            entry["beat"] = beat
        clean[point_id] = entry
    return clean


def write_digest(db: Database, manuscript: dict, payload=None,
                 dispositions=None, prefix: str | None = None,
                 replace: bool = False, show: bool = False) -> dict:
    """The deterministic channel to the pinned original (UC-B).

    Four shapes, one verb: bare it PRINTS the pinned source text (the file
    on disk was truncated at start; the old essay lives in
    `source_version_id`); with JSON on stdin it PERSISTS the digest; with
    dispositions it MERGES per-point verdicts; with `show` it reports what
    is stored. Refused outright on a writeup that created its file —
    there is no source essay to digest."""
    writeup = _writeup(db, manuscript, prefix)
    if writeup["status"] != "active":
        raise ValueError(f"writeup {writeup['id']} is {writeup['status']}")
    meta = loads(writeup["metadata"], {})
    source = revisions.version_by_id(db, writeup["source_version_id"])
    # Under whichever name the file had when the version was pinned.
    source_text = _version_text(db, writeup["source_version_id"],
                                writeup["file"]) or ""
    # Two conditions, two truths. Collapsing them into one message told a
    # rewrite over a blank source that "this writeup created" its file,
    # which it did not — a small lie about the writeup's own history, in
    # the one message whose whole job is to say what kind of writeup this
    # is. `created_file` is the discriminator, never emptiness.
    if meta.get("created_file"):
        raise ValueError(
            f"this writeup created {writeup['file']}; there is no source "
            f"essay to digest. A digest models a REWRITE of an existing "
            f"essay (design §13.2).")
    if not source_text.strip():
        raise ValueError(
            f"{writeup['file']}'s pinned source is empty; there is nothing "
            f"to digest. A digest models a REWRITE of an existing essay "
            f"(design §13.2).")

    if show:
        return {"mode": "show", "writeup_id": writeup["id"],
                "file": writeup["file"], "digest": meta.get("digest"),
                "accounting": _accounting(writeup)}

    if dispositions is not None:
        digest = meta.get("digest")
        if not digest:
            raise ValueError(
                "no digest recorded yet — record it first: write digest "
                "(JSON on stdin)")
        clean = _validate_dispositions(writeup, digest, dispositions)
        stored = meta.get("dispositions") or {}
        # Merge, not replace, later wins — and report the overwrite. A
        # re-recorded id is a real editorial change of mind, and hiding it
        # would be dishonest.
        overwritten = []
        for point_id, entry in clean.items():
            if point_id in stored and stored[point_id] != entry:
                overwritten.append(
                    f"{point_id}: {stored[point_id]['disposition']} → "
                    f"{entry['disposition']}")
            stored[point_id] = entry
        meta["dispositions"] = stored
        db.update("writeups", writeup["id"], {"metadata": json.dumps(meta)})
        writeup["metadata"] = json.dumps(meta)
        return {"mode": "dispositions", "writeup_id": writeup["id"],
                "recorded": len(clean),
                "kept": sum(1 for e in clean.values()
                            if e["disposition"] == "kept"),
                "removed": sum(1 for e in clean.values()
                               if e["disposition"] == "removed"),
                "overwritten": overwritten,
                "accounting": _accounting(writeup)}

    if payload is not None:
        digest = _validate_digest(db, manuscript, payload)
        existing = meta.get("digest")
        if existing and not replace:
            raise ValueError(
                "a digest is already recorded for this writeup — pass "
                "--replace to replace it")
        if existing:
            # RISK K7: --replace is the only way to lose recorded work.
            recorded = meta.get("dispositions") or {}
            new_ids = {item["id"] for item in digest["points"]}
            lost = sorted(i for i in recorded if i not in new_ids)
            if lost:
                raise ValueError(
                    f"refusing to replace: {', '.join(lost)} already have "
                    f"recorded dispositions and are absent from the new "
                    f"digest")
        digest["source_version_id"] = writeup["source_version_id"]
        digest["source_file"] = writeup["file"]
        digest["recorded_at"] = now_iso()
        digest["point_count"] = len(digest["points"])
        meta["digest"] = digest
        db.update("writeups", writeup["id"], {"metadata": json.dumps(meta)})
        writeup["metadata"] = json.dumps(meta)
        return {"mode": "recorded", "writeup_id": writeup["id"],
                "digest": digest, "replaced": bool(existing),
                "accounting": _accounting(writeup)}

    return {"mode": "source", "writeup_id": writeup["id"],
            "file": writeup["file"], "source_text": source_text,
            "source_version_no": source["version_no"],
            "source_chars": len(source_text)}


def _scope_drift(db: Database, manuscript: dict, writeup: dict,
                 block: dict) -> tuple[list[dict], list[dict]]:
    """What has moved under a ratified set (design-intent-scope §1.6).

    `newly_in_scope` is derived-now minus members minus ignored: an
    intent DECLARED or RE-SCOPED after ratification. It is reported and
    never joined — membership after the freeze changes only by an
    authorial verb. `stale_members` are members whose intent has since
    completed or been abandoned: a note, not a block, because the writeup
    is still honest about having served them."""
    from . import passes

    if not block:
        return [], []
    member_ids = {m["id"] for m in block.get("members") or []}
    ignored = set(block.get("ignored") or [])
    newly = [
        {"id": row["id"], "statement": row["statement"],
         "scope": row["scope"],
         "tier": passes.scope_tier(manuscript, writeup["file"], row["scope"])
         or "outside"}
        for row in passes.intents_in_scope(db, manuscript, writeup["file"],
                                           "active")
        if row["id"] not in member_ids and row["id"] not in ignored]
    stale = []
    for member in block.get("members") or []:
        row = db.one("SELECT status FROM declared_intents WHERE id = ?",
                     (member["id"],))
        status = row["status"] if row else "gone"
        if status != "active":
            stale.append({**member, "status": status})
    return sorted(newly, key=lambda m: m["id"]), stale


def write_status(db: Database, manuscript: dict, prefix: str | None = None) -> dict:
    """The resume entry point: where the writeup stands, what's next.

    The brief and the removal accounting are reprinted here on EVERY
    resume, which is what makes the tally at `write complete` unsurprising
    (design §13.2: an author who ignores it at completion has ignored it
    repeatedly, deliberately)."""
    writeup = _writeup(db, manuscript, prefix)
    plan = loads(writeup["plan"], [])
    cursor = writeup["cursor"]
    current = plan[cursor] if cursor < len(plan) else None
    pending = _beat_proposal(db, writeup, current["n"]) if current else None
    meta = loads(writeup["metadata"], {})
    # The resume view warns about a marker the author has edited around;
    # it never repairs one. (A file that is STILL only the placeholder is
    # the ordinary mid-rewrite state and is not flagged here — the
    # drafting context already says the essay is in flight.)
    _path = Path(manuscript["path"]) / writeup["file"]
    _disk = _path.read_text(encoding="utf-8") if _path.exists() else ""
    block = _intent_block(writeup)
    newly, stale_members = _scope_drift(db, manuscript, writeup, block)
    return {
        "writeup": {k: writeup[k] for k in
                    ("id", "intent_id", "file", "mode", "status",
                     "source_version_id", "cursor")},
        "intents": block,
        "intents_view": (_members_view(block)
                         if block else []),
        "newly_in_scope": newly,
        "stale_members": stale_members,
        "plan": plan,
        "current_beat": current,
        "pending_proposal": dict(pending) if pending else None,
        "learnings": loads(writeup["learnings"], []),
        "tallies": _beat_tallies(db, writeup),
        "brief": meta.get("brief"),
        "created_file": bool(meta.get("created_file")),
        "digest": meta.get("digest"),
        # One model drafts one writeup (design §8): the cache is
        # model-scoped and the voice should not have a seam. Both are
        # metadata, so a resumed writeup can show the seam with no schema
        # change and no index.
        "drafting_model": meta.get("drafting_model"),
        "drafting_models": meta.get("drafting_models") or [],
        "marker_present": marker_present(_disk) and not is_placeholder(_disk),
        "accounting": _accounting(writeup),
        "drafting_context": drafting_context_for_write_status(db, manuscript, writeup),
    }


def _bump_seq(db: Database, writeup: dict) -> int:
    """Advance the writeup's state sequence. Every event that changes what
    a drafter must see — a verdict, a replan, a learning — bumps it, and
    a payload assembled under an older sequence is stale by definition.
    This is the mechanical form of the author's ruling (2026-09-05):
    "the whole point of the workflow is to take into account everything
    that has happened so far."
    """
    meta = loads(writeup["metadata"], {})
    meta["seq"] = int(meta.get("seq", 0)) + 1
    db.update("writeups", writeup["id"], {"metadata": json.dumps(meta)})
    writeup["metadata"] = json.dumps(meta)
    return meta["seq"]


def _stamp_assembly(db: Database, writeup: dict, beat: dict,
                    payload) -> None:
    """`write draft --dry-run` records that the payload for THIS beat was
    assembled under the CURRENT sequence. `write propose` refuses without
    it."""
    meta = loads(writeup["metadata"], {})
    meta["assembly"] = {"n": beat["n"], "seq": int(meta.get("seq", 0)),
                        "at": now_iso(), "hashes": payload.hashes}
    db.update("writeups", writeup["id"], {"metadata": json.dumps(meta)})
    writeup["metadata"] = json.dumps(meta)


def _assembly_gate(writeup: dict, beat: dict, verb: str) -> dict:
    meta = loads(writeup["metadata"], {})
    stamp = meta.get("assembly") or {}
    seq = int(meta.get("seq", 0))
    if stamp.get("n") == beat["n"] and int(stamp.get("seq", -1)) == seq:
        return stamp
    if stamp:
        why = ("a verdict, a replan or a learning has happened since"
               if stamp.get("n") == beat["n"]
               else f"it was assembled for beat n={stamp.get('n')}")
    else:
        why = "none has been assembled for this writeup"
    raise ValueError(
        f"{verb} refused: no payload for beat n={beat['n']} has been "
        f"assembled since the last change of state ({why}). Run "
        f"'write draft --dry-run' first — the drafter must see the "
        f"current accepted text, the current plan and the author's last "
        f"verdict, not a recollection of them.")


def write_show(db: Database, manuscript: dict, prefix: str | None = None
               ) -> dict:
    """The pending proposal for the current beat, plain and MARKED: every
    span that differs from the pinned original in bold, a paragraph with
    no counterpart bold whole (author ruling 2026-09-06: "bold the
    changed sections in each beat"). Presentation only; no writes."""
    from . import lint as lint_mod

    writeup = _writeup(db, manuscript, prefix)
    beat = _current_beat(writeup)
    proposal = _beat_proposal(db, writeup, beat["n"])
    if not proposal:
        raise LookupError(f"nothing proposed for beat {beat['n']} — "
                          "write propose first")
    original = _version_text(db, writeup.get("source_version_id"),
                             writeup["file"])
    if original and is_placeholder(original):
        original = None
    draft = proposal["suggestion"]
    marked = (lint_mod.mark_changes(draft, original) if original
              else f"**{draft.strip()}**")
    return {"beat": beat, "draft": draft, "marked": marked,
            "why": proposal["explanation"], "rewrite": bool(original),
            "guidance_id": proposal["id"]}


LANDED_EXACT = 0.92
LANDED_CHANGED = 0.40


def write_landed(db: Database, manuscript: dict, prefix: str | None = None,
                 text: str | None = None) -> dict:
    """Parallel-edit mode's closing check (author ruling 2026-09-06): the
    author carried the beats into the Doc by hand while the loop ran, the
    Doc was pulled with the Doc winning, and now every ACCEPTED beat is
    looked for in the file — paragraph by paragraph, by word-sequence
    similarity. `exact` ≥ LANDED_EXACT, `changed` ≥ LANDED_CHANGED (the
    author reworded it, their words win), else `missing`. Paragraphs of
    the file that match no accepted beat are the author's own additions
    and are reported as `extra`, never as faults. Read-only."""
    from . import lint as lint_mod

    writeup = _writeup(db, manuscript, prefix)
    rows = db.all(
        "SELECT * FROM guidance_history WHERE batch_id = ? AND kind = ? "
        "AND state IN ('accepted', 'modified') "
        "ORDER BY batch_index, created_at", (writeup["id"], BEAT_KIND))
    if text is None:
        path = Path(manuscript["path"]) / writeup["file"]
        text = path.read_text(encoding="utf-8") if path.exists() else ""
    doc_paras = lint_mod.paragraphs(text)
    matched: set[int] = set()
    beats = []
    for row in rows:
        meta = loads(row["metadata"], {})
        accepted = (meta.get("accepted_text") if row["state"] == "modified"
                    else row["suggestion"]) or ""
        entry = {"n": row["batch_index"], "exact": 0, "changed": 0,
                 "missing": 0, "paragraphs": [], "state": row["state"]}
        for unit in lint_mod.paragraphs(accepted):
            k, ratio = lint_mod.best_match(unit, doc_paras)
            if k is not None and ratio >= LANDED_EXACT:
                verdict = "exact"
            elif k is not None and ratio >= LANDED_CHANGED:
                verdict = "changed"
            else:
                verdict, k = "missing", None
            if k is not None:
                matched.add(k)
            entry[verdict] += 1
            entry["paragraphs"].append(
                {"verdict": verdict, "ratio": ratio, "doc_index": k,
                 "head": " ".join(unit.split())[:90]})
        beats.append(entry)
    extra = [{"doc_index": k, "head": " ".join(p.split())[:90]}
             for k, p in enumerate(doc_paras) if k not in matched
             and not lint_mod.is_heading(p)]
    return {"writeup_id": writeup["id"], "file": writeup["file"],
            "beats": beats, "extra": extra,
            "totals": {"exact": sum(b["exact"] for b in beats),
                       "changed": sum(b["changed"] for b in beats),
                       "missing": sum(b["missing"] for b in beats)}}


def write_critique(db: Database, manuscript: dict, text: str,
                   prefix: str | None = None) -> dict:
    """Assemble the critic's payload for one draft of the current beat —
    deterministic, no model call — and stamp the writeup with the draft's
    hash so `write propose` can require that the critic saw THIS draft
    under THIS state. Returns the payload text and the lint report."""
    from . import critic as crt
    from . import lint as lint_mod

    writeup = _writeup(db, manuscript, prefix)
    if writeup["status"] != "active":
        raise ValueError(f"writeup {writeup['id']} is {writeup['status']}")
    if not text or not text.strip():
        raise ValueError("no draft text on stdin")
    beat = _current_beat(writeup)
    _assembly_gate(writeup, beat, "write critique")
    report = crt.lint_draft(db, manuscript, writeup["file"], text,
                            writeup=writeup)
    payload = crt.assemble(db, manuscript, writeup, beat, text, report)
    meta = loads(writeup["metadata"], {})
    meta["critique"] = {"n": beat["n"], "seq": int(meta.get("seq", 0)),
                        "draft_sha": lint_mod.sha(text), "at": now_iso()}
    db.update("writeups", writeup["id"], {"metadata": json.dumps(meta)})
    return {"writeup_id": writeup["id"], "beat": beat, "payload": payload,
            "lint": report, "prompt_location": crt.prompt_location()}


def write_propose(db: Database, manuscript: dict, text: str, explanation: str,
                  prefix: str | None = None, *, critique: str | None = None,
                  no_critic: str | None = None,
                  lint_override: str | None = None,
                  gated: bool = True) -> dict:
    """Register a draft for the current beat as a reviewable item. The
    explanation is mandatory — which concepts the draft realizes, what
    precedent it follows — because that is what verdict evidence hangs off.

    Three gates stand in front of the row when `gated` (the chat-mode
    road; the native `write draft` call assembles its own payload and
    passes `gated=False`):

    1. a payload was assembled for this beat since the last change of
       state (`_assembly_gate`);
    2. the deterministic lint has no ERROR — or `lint_override` names why
       the flagged text stands (a refrain, a quotation), recorded on the
       row as evidence;
    3. an independent critic passed THIS draft (`critique` is the report,
       `write critique` stamped the hash) — or `no_critic` names why the
       beat goes to the author unchecked (the author dictated it), also
       recorded."""
    from . import critic as crt
    from . import lint as lint_mod

    writeup = _writeup(db, manuscript, prefix)
    if writeup["status"] != "active":
        raise ValueError(f"writeup {writeup['id']} is {writeup['status']}")
    _checkout_gate(db, manuscript, writeup["file"])
    if not text or not text.strip():
        raise ValueError("no draft text on stdin")
    if not explanation or not explanation.strip():
        raise ValueError("--why is required: which concepts this draft "
                         "realizes, which precedent it follows, length vs budget")
    beat = _current_beat(writeup)
    provenance: dict = {}
    if gated:
        dictated = bool((no_critic or "").strip())
        if not dictated:
            # Text the author dictated was conditioned on nothing, so it
            # needs no payload and no critic; the reason is recorded. A
            # DRAFTED beat needs both.
            stamp = _assembly_gate(writeup, beat, "write propose")
            provenance["assembly"] = stamp.get("hashes")
        report = crt.lint_draft(db, manuscript, writeup["file"], text,
                                writeup=writeup)
        provenance["lint"] = report.codes()
        if report.errors:
            if not (lint_override or "").strip():
                rendered = lint_mod.render(
                    lint_mod.Report(report.errors), "LINT ERRORS")
                raise ValueError(
                    f"write propose refused — the draft breaks a ratified "
                    f"law mechanically:\n{rendered}\nFix the draft, or "
                    f"pass --lint-override \"<why this text stands>\" "
                    f"(recorded as evidence).")
            provenance["lint_override"] = lint_override.strip()
        meta = loads(writeup["metadata"], {})
        seen = meta.get("critique") or {}
        fresh = (seen.get("n") == beat["n"]
                 and int(seen.get("seq", -1)) == int(meta.get("seq", 0))
                 and seen.get("draft_sha") == lint_mod.sha(text))
        if (no_critic or "").strip():
            provenance["critic"] = f"skipped: {no_critic.strip()}"
        else:
            if not fresh:
                raise ValueError(
                    "write propose refused: no critic has seen THIS draft "
                    "under the current state. Run 'write critique' with "
                    "the draft on stdin, have the critic (a clean-context "
                    "subagent) answer it, and pass the report with "
                    "--critique <file>; or --no-critic \"<why>\" when the "
                    "author dictated the text.")
            if not (critique or "").strip():
                raise ValueError(
                    "write propose refused: --critique <file> (the critic's "
                    "report) is required, or --no-critic \"<why>\".")
            parsed = crt.parse_report(critique)
            if parsed["verdict"] != "PASS":
                raise ValueError(
                    "write propose refused: the critic's verdict is FAIL. "
                    "Redraft against its findings and run 'write critique' "
                    "again:\n  - " + "\n  - ".join(parsed["findings"]))
            provenance["critic"] = "pass"
    session, _ = ensure_session(db, manuscript)
    # A redraft supersedes the pending proposal; reviewed rows are history.
    db.conn.execute(
        "UPDATE guidance_history SET state = 'superseded' "
        "WHERE batch_id = ? AND batch_index = ? AND state = 'proposed'",
        (writeup["id"], beat["n"]),
    )
    db.conn.commit()
    row = ko_fields("gd")
    row.update(
        manuscript_id=manuscript["id"], session_id=session["id"],
        intent_id=writeup["intent_id"], batch_id=writeup["id"],
        batch_index=beat["n"], kind=BEAT_KIND,
        suggestion=text.strip(), explanation=explanation.strip(),
        state="proposed",
    )
    if provenance:
        row_meta = loads(row.get("metadata"), {})
        row_meta["gates"] = provenance
        row["metadata"] = json.dumps(row_meta)
    db.insert("guidance_history", row)
    return {"writeup_id": writeup["id"], "beat": beat, "guidance_id": row["id"],
            "gates": provenance}

def cache_cold(client, first_draft: bool, cache_read: int) -> bool:
    """Whether this draft should print §4's loud zero-cache-reads warning.

    The whole verification of the cache layer, in one predicate — no test
    can watch `cache_control` in flight (the hermetic suite is a raw-HTTP
    stub, the live-optional suite runs on the cheap tier), so the usage
    line is the only instrument the author has, and this is what decides
    whether it shouts.

    All four conditions are load-bearing. Caching must be ON (`cache =
    false` is a deliberate retreat, not a fault). It must not be the
    writeup's FIRST draft (there is nothing yet to hit). The model must
    actually advertise prompt caching, or the warning fires on every
    offline run and trains the author to ignore the one time it matters.
    And the read must be zero — a beat loop showing zero cache reads has
    a silent invalidator and, per §4, should say so loudly."""
    from . import llm as llm_mod

    return bool(client.cache and not first_draft and cache_read == 0
                and llm_mod.caching_available(client.model, client.provider))


def write_draft(db: Database, manuscript: dict, config: dict,
                prefix: str | None = None, dry_run: bool = False,
                on_start=None) -> dict:
    """Draft the current beat programmatically and register it.

    The one LLM call on the write path (design-write-draft.md §1). Every
    gate runs BEFORE the call, so a refused draft costs nothing and leaves
    no row; and `write_propose` is the LAST statement of the success path,
    so no failed, refused or unparseable draft can ever leave a pending
    proposal (§1.6's ordering invariant).

    `on_start(info)` is called once the gates have passed and the payload
    is assembled, immediately before the model call — a beat with adaptive
    thinking runs minutes, and a terminal that says nothing first looks
    hung (risk R-d).

    Deliberately NOT a gate: summary freshness. `write start` already
    gated it; a neighbour that goes stale mid-chapter is warned about, not
    blocked, and the `!! ` lines travel into the payload so the model sees
    the warning too (Q1, default = warn)."""
    from . import llm as llm_mod
    from . import summaries as sums
    from . import writing

    writeup = _writeup(db, manuscript, prefix)
    if writeup["status"] != "active":
        raise ValueError(f"writeup {writeup['id']} is {writeup['status']}")
    _checkout_gate(db, manuscript, writeup["file"])
    beat = _current_beat(writeup)
    if not (config.get("llm", {}) or {}).get("enabled"):
        raise ValueError(
            "the LLM is disabled ([llm] enabled = false) — beat drafting is "
            "the one call that cannot degrade to a heuristic. Enable it, or "
            "draft the beat yourself and register it with "
            "'write propose --why …'.")
    # ONE capture for this invocation (Stream AC's convention): the
    # context the model is sent is the context assembled here, not a
    # second read a parallel session could have changed underneath it.
    capture = sums.capture(db, manuscript)
    payload = writing.assemble(db, manuscript, writeup, beat,
                               capture=capture)
    meta = loads(writeup["metadata"], {})
    previous_model = meta.get("drafting_model")
    first_draft = not previous_model
    info = {"writeup": writeup, "beat": beat,
            "beats_drafted": len(meta.get("drafting_beats", [])),
            "payload_hashes": payload.hashes,
            "payload_sizes": payload.sizes,
            "prompt_location": writing.prompt_location()}
    if dry_run:
        # The `[writing]`-model and vendor-key gates are BELOW this return,
        # deliberately (author ruling 2026-08-30; design §15.10). Assembling
        # and printing the payload needs neither a model nor a key, and with
        # `[writing]` absent from the shipped config the dry run IS the
        # drafting flow: it hands the conversation the exact deterministic
        # payload and the registered prompt to draft against. Gating it on
        # the billed path's configuration withheld the audit instrument
        # along with the call it was meant to stop.
        #
        # Every gate ABOVE this line still runs on a dry run — writeup
        # status, the checkout gate, a ratified plan and a beat to draft,
        # `[llm] enabled` — so a dry run on an unplanned writeup refuses
        # rather than printing an empty payload. Nothing mutating precedes
        # it: on_start, the call, and write_propose are all below.
        #
        # The model is REPORTED when `[writing]` names one (reading a name
        # is not a gate) and is None when it does not.
        named = ((config.get("writing", {}) or {}).get("model") or "").strip()
        _stamp_assembly(db, writeup, beat, payload)
        return {**info, "model": named or None, "model_changed_from": None,
                "dry_run": True, "payload": payload}
    client = llm_mod.writing_llm(config)   # refuses on [writing]; key in draft()
    changed_from = (previous_model
                    if previous_model and previous_model != client.model
                    else None)
    info = {**info, "model": client.model, "model_changed_from": changed_from}
    if on_start:
        on_start(info)
    result = client.draft(payload.system_blocks, payload.user_blocks)
    parsed = writing.parse_reply(result.text)
    usage = {"line": client.stats_line(),
             "cache_read": result.cache_read,
             "cache_write": result.cache_write,
             "input_tokens": result.prompt_tokens,
             "output_tokens": result.completion_tokens}
    usage["cache_cold"] = cache_cold(client, first_draft, result.cache_read)
    if isinstance(parsed, writing.Blocked):
        # §13.3 made mechanical: a beat that needs an ungrounded fact
        # becomes a question, never an invention. Nothing is registered
        # and the cursor does not move.
        return {**info, "blocked": True, "reason": parsed.reason,
                "question": parsed.question, "usage": usage}

    # Registration is the last thing that can fail, so it goes first among
    # the writes. Unmodified, unwrapped, un-parameterized: the row, the
    # mandatory --why, supersede-on-redraft, the verdict evidence and the
    # policy reinforcement are byte-for-byte what `write propose` makes.
    proposal = write_propose(db, manuscript, text=parsed.text,
                             explanation=parsed.why, prefix=prefix,
                             gated=False)

    # Bookkeeping AFTER the row exists. Recording it first would leave a
    # writeup claiming to have been drafted by a model on a beat that was
    # never registered — a raced checkout, or any late refusal inside
    # write_propose, and the metadata would be residue about work that
    # did not happen. The model-change warning is unaffected: it was
    # computed from the metadata as it stood before this call.
    meta["drafting_model"] = client.model
    models = meta.get("drafting_models") or []
    if client.model not in models:
        models.append(client.model)
    meta["drafting_models"] = models
    beats = meta.get("drafting_beats") or []
    if beat["n"] not in beats:
        beats.append(beat["n"])
    meta["drafting_beats"] = beats
    db.update("writeups", writeup["id"], {"metadata": json.dumps(meta)})
    return {**info, "blocked": False, "why": parsed.why,
            "self_check": parsed.self_check, "draft": parsed.text,
            "guidance_id": proposal["guidance_id"], "usage": usage}


def _beat_already_on_disk(existing: str, accepted: str) -> bool:
    """True when `accepted` is already the essay's final section.

    `write_accept` writes the beat to disk before it records the review
    and advances the cursor. A crash (or exception) between those leaves
    the proposal still `proposed` while the file already holds the beat;
    a bare retry must finish the DB half without appending again."""
    body = existing.rstrip("\n")
    beat = accepted.rstrip("\n")
    if not beat:
        return False
    if body == beat:
        return True
    return body.endswith("\n\n" + beat)


def write_accept(db: Database, manuscript: dict, config: dict,
                 text: str | None = None, reason: str | None = None,
                 prefix: str | None = None,
                 llm: LLMClient | None = None) -> dict:
    """The atomic step 4: the accepted text is appended to the file, the
    revision is collected (transitions attach to the episode), the verdict
    is recorded through the review pathway, and the cursor advances. With
    reworded text on stdin the decision is 'modified' and the draft→final
    diff is recoverable (draft in the guidance row, final in the version).

    Idempotent on resume: if a prior attempt already landed the beat on
    disk but died before the proposal/cursor commit, a retry finishes the
    commit without duplicating the text."""
    writeup = _writeup(db, manuscript, prefix)
    if writeup["status"] != "active":
        raise ValueError(f"writeup {writeup['id']} is {writeup['status']}")
    _checkout_gate(db, manuscript, writeup["file"])
    beat = _current_beat(writeup)
    proposal = _beat_proposal(db, writeup, beat["n"])
    if not proposal:
        raise LookupError(f"nothing proposed for beat {beat['n']} — "
                          "write propose first")
    accepted = (text if text and text.strip() else proposal["suggestion"]).strip()
    decision = "accepted" if accepted == proposal["suggestion"].strip() else "modified"

    path = Path(manuscript["path"]) / writeup["file"]
    existing = path.read_text(encoding="utf-8")
    if is_placeholder(existing):
        # The FIRST accepted beat REPLACES the placeholder rather than
        # appending after it. Without this the marker would be prepended
        # to the essay and would ship — the "never in a finished essay"
        # leak. (write_complete is the second, independent check.)
        existing = ""
    if not _beat_already_on_disk(existing, accepted):
        prefix_text = existing.rstrip("\n") + "\n\n" if existing.strip() else ""
        path.write_text(prefix_text + accepted + "\n", encoding="utf-8")

    session, _ = ensure_session(db, manuscript)
    # ONE episode for the whole verb, resolved BEFORE the collect: the
    # transitions and the verdict must not be able to disagree about
    # which intent this beat served.
    episode = _writeup_episode(db, manuscript, writeup, session)
    report = collect(db, manuscript, config, source="write-accept",
                     episode=episode)
    if decision == "modified":
        meta = loads(proposal["metadata"], {})
        meta["accepted_text"] = accepted
        # The beat's birth stamp names the chat that PROPOSED it; this
        # names the one that accepted it. When they differ — the resumable
        # writeup case — that seam is the thing the author most wants to
        # see, and it is one line.
        meta["accepted_by"] = clients.current().key()
        db.update("guidance_history", proposal["id"],
                  {"metadata": json.dumps(meta)})
    review_result = bel.record_review(
        db, manuscript["id"], dict(proposal), decision, reason,
        episode["id"], llm=llm,
    )
    plan = loads(writeup["plan"], [])
    db.update("writeups", writeup["id"], {"cursor": writeup["cursor"] + 1})
    _bump_seq(db, writeup)
    done = writeup["cursor"] + 1 >= len(plan)
    next_beat = plan[writeup["cursor"] + 1] if not done else None
    return {"decision": decision, "beat": beat, "collect": report,
            "review": review_result, "next_beat": next_beat,
            "plan_complete": done}


def write_reject(db: Database, manuscript: dict, reason: str,
                 prefix: str | None = None,
                 llm: LLMClient | None = None) -> dict:
    """Reject the pending draft. The reason is required at the tool level:
    an explained rejection is the highest-value evidence the system can
    receive, and beat rejections without a why teach nothing."""
    if not reason or not reason.strip():
        raise ValueError("--reason is required: the author's why, verbatim")
    writeup = _writeup(db, manuscript, prefix)
    if writeup["status"] != "active":
        raise ValueError(f"writeup {writeup['id']} is {writeup['status']}")
    beat = _current_beat(writeup)
    proposal = _beat_proposal(db, writeup, beat["n"])
    if not proposal:
        raise LookupError(f"nothing proposed for beat {beat['n']} — "
                          "write propose first")
    session, _ = ensure_session(db, manuscript)
    episode = _writeup_episode(db, manuscript, writeup, session)
    review_result = bel.record_review(
        db, manuscript["id"], dict(proposal), "rejected", reason.strip(),
        episode["id"], llm=llm,
    )
    _bump_seq(db, writeup)
    return {"beat": beat, "review": review_result,
            "note": "cursor unchanged — redraft with the reason in context"}


def write_learn(db: Database, manuscript: dict, lesson: str,
                prefix: str | None = None) -> dict:
    """Append a distilled session lesson (recorded only when a pattern
    recurs across verdicts). Session-local scaffolding: episode analysis at
    completion is what promotes recurring lessons through ratification."""
    if not lesson or not lesson.strip():
        raise ValueError("empty lesson")
    writeup = _writeup(db, manuscript, prefix)
    learnings = loads(writeup["learnings"], [])
    learnings.append(lesson.strip())
    db.update("writeups", writeup["id"], {"learnings": json.dumps(learnings)})
    _bump_seq(db, writeup)
    return {"writeup_id": writeup["id"], "learnings": learnings}


def _intent_dispositions(writeup: dict, block: dict) -> list[dict]:
    """Per member: served, deferred, or UNSERVED (design §1.8).

    A beat spec MAY tag the intents it serves, like the digest's point
    ids; an UNTAGGED beat counts toward every member. "Accepted" means
    the cursor advanced past the beat — `write_accept` is the only thing
    that advances it."""
    if not block:
        return []
    plan = loads(writeup["plan"], [])
    accepted = plan[:writeup["cursor"]]
    untagged = any(not (b.get("intents") or []) for b in accepted)
    tagged: set[str] = set()
    for beat in accepted:
        tagged.update(beat.get("intents") or [])
    deferred = block.get("deferred") or {}
    out = []
    for member in block.get("members") or []:
        entry = dict(member)
        if member["id"] in deferred:
            entry["disposition"] = "deferred"
            entry["reason"] = deferred[member["id"]].get("reason")
        elif untagged or member["id"] in tagged:
            entry["disposition"] = "served"
        else:
            entry["disposition"] = "unserved"
        entry["beats"] = len(accepted)
        out.append(entry)
    return out


def _record_served_by(db: Database, writeup: dict,
                      dispositions: list[dict]) -> None:
    """One dedup-append entry on each member intent's OWN row, so a
    chapter-wide intent's completion analysis can see the three essays
    rewritten under it without a group object ever existing. Deduped by
    writeup id — re-completing never doubles a row."""
    stamp = now_iso()
    for entry in dispositions:
        row = db.one("SELECT * FROM declared_intents WHERE id = ?",
                     (entry["id"],))
        if row is None:
            continue
        meta = loads(row["metadata"], {}) or {}
        served = [s for s in (meta.get("served_by") or [])
                  if s.get("writeup") != writeup["id"]]
        served.append({"writeup": writeup["id"], "file": writeup["file"],
                       "role": entry.get("role", "secondary"),
                       "disposition": entry["disposition"],
                       "beats": entry.get("beats", 0), "at": stamp})
        meta["served_by"] = served
        db.update("declared_intents", row["id"],
                  {"metadata": json.dumps(meta)})


def write_complete(db: Database, manuscript: dict, config: dict,
                   prefix: str | None = None) -> dict:
    """Close the writeup: final collect, then the extraction pass that was
    deferred during the loop (per-beat collects are deterministic-only).
    Intent completion stays a separate, conversational complete_intent.

    Two things happen before that collect. A writeup that created its file
    registers it in toc.toml at the declared placement — without it the
    essay is finished, on disk, and structurally invisible, and the next
    pass in its neighbourhood is refused for a file the author believes is
    done. And a writeup carrying a digest gets its removal accounting
    computed and PERSISTED, so the number is in history rather than only
    in the author's scrollback. The accounting warns; it never blocks
    (design §13.2)."""
    from . import structure as struct

    writeup = _writeup(db, manuscript, prefix)
    if writeup["status"] != "active":
        raise ValueError(f"writeup {writeup['id']} is {writeup['status']}")
    meta = loads(writeup["metadata"], {})
    path = Path(manuscript["path"]) / writeup["file"]
    # BEFORE anything mutates. A file that is still ONLY the placeholder
    # has had no beat accepted: completing here would record the marker
    # as the finished essay, register a toc entry for it, and leave the
    # author's real essay only in the database. That is structural
    # integrity, not editorial judgment, so it refuses rather than warns
    # (§13.2's report-don't-block is about unaccounted digest points).
    # `write abandon` is what the author means when zero beats landed.
    disk_text = path.read_text(encoding="utf-8") if path.exists() else ""
    if is_placeholder(disk_text):
        raise ValueError(
            f"{writeup['file']} still holds only the mid-rewrite "
            f"placeholder — no beat has been accepted, so completing would "
            f"record the marker as the finished essay and leave the old one "
            f"only in the database. Put the old essay back with "
            f"'write abandon', or draft a beat first.")
    # The weaker case: the author hand-edited around the marker. That is
    # AUTHORED content, so it is reported and never silently removed.
    marker_survives = marker_present(disk_text)
    placement = meta.get("placement")
    toc_registered = None
    toc_stanza = None
    if (meta.get("created_file") and placement and path.exists()
            and path.read_text(encoding="utf-8").strip()):
        toc_path = Path(manuscript["path"]) / struct.TOC_FILENAME
        toc_text = (toc_path.read_text(encoding="utf-8")
                    if toc_path.exists() else "")
        outcome = struct.insert_toc_entry(toc_text, writeup["file"], placement)
        if outcome is None:
            toc_registered = False
            # No anchor found, so no parent to carry: the stanza the author
            # pastes is the minimal honest one.
            toc_stanza = f'[[chapter]]\nfile = "{writeup["file"]}"\n'
        else:
            new_text, toc_stanza = outcome
            # The toc write must precede the collect below, so the
            # structural change lands in the same version as the prose.
            if new_text != toc_text:
                toc_path.write_text(new_text, encoding="utf-8")
            toc_registered = True
    accounting = _accounting(writeup)
    block = _intent_block(writeup)
    dispositions = _intent_dispositions(writeup, block)
    if accounting is not None:
        meta["accounting_at_complete"] = {
            "kept": len(accounting["kept"]),
            "removed": len(accounting["removed"]),
            "unaccounted": accounting["unaccounted"],
        }
    if dispositions:
        # The same metadata pass that persists the removal accounting.
        meta["intent_dispositions"] = {
            e["id"]: e["disposition"] for e in dispositions}
    if accounting is not None or dispositions:
        db.update("writeups", writeup["id"], {"metadata": json.dumps(meta)})
    _record_served_by(db, writeup, dispositions)
    # The writeup's LAST collect, and it belongs to the primary exactly as
    # every per-beat one does. It is usually a no-op — nothing has moved
    # since the final accept — but "usually" is not "never": a doc pull,
    # or the author's own hand edit between the last beat and this verb,
    # makes it a real collect with real transitions, and those would land
    # on the session's most recently created open episode, whatever intent
    # it belonged to. Same defect, same fix, one site later.
    session, _ = ensure_session(db, manuscript)
    report = collect(db, manuscript, config, source="write-complete",
                     episode=_writeup_episode(db, manuscript, writeup,
                                              session))
    # No extraction here either: the concept graph is mined on request
    # (ruling §0.9), and the report's summary_hint says what to rebuild.
    plan = loads(writeup["plan"], [])
    remaining = max(0, len(plan) - writeup["cursor"])
    db.update("writeups", writeup["id"], {"status": "completed"})
    return {"writeup_id": writeup["id"], "intent_id": writeup["intent_id"],
            "intent_dispositions": dispositions,
            "beats_done": writeup["cursor"], "beats_unwritten": remaining,
            "tallies": _beat_tallies(db, writeup),
            "learnings": loads(writeup["learnings"], []),
            # A completed essay's record should say what wrote it (Q7).
            "drafting_models": meta.get("drafting_models") or [],
            "accounting": accounting, "toc_registered": toc_registered,
            "toc_stanza": toc_stanza, "toc_placement": placement,
            "marker_present": marker_survives,
            "summary_hint": writeup["file"],
            "collect": report}


def write_abandon(db: Database, manuscript: dict, config: dict,
                  prefix: str | None = None) -> dict:
    """Abandon the writeup and restore the file from the pinned source
    version — a truncated file with a dead writeup is the worst end state.

    For a writeup that CREATED its file (UC-A) the restore target is
    nonexistence, so the file is deleted. The pinned version does not
    contain the file at all; without this branch the restore silently
    did nothing and reported 'source version missing' — technically true,
    entirely misleading, and it left the file behind."""
    # Snapshot whatever the author has on disk right now — even a
    # half-typed, never-collected draft — before it gets overwritten by
    # the restored source text below (BUG-2 / A1: a destructive write
    # must never be the first thing that observes the current state).
    # RISK K2: this stays the FIRST statement. Deleting above it would
    # take an author's uncollected text with no recovery point at all.
    collect(db, manuscript, config, source="pre-write-abandon")
    writeup = _writeup(db, manuscript, prefix)
    if writeup["status"] != "active":
        raise ValueError(f"writeup {writeup['id']} is {writeup['status']}")
    path = Path(manuscript["path"]) / writeup["file"]
    if loads(writeup["metadata"], {}).get("created_file"):
        preserved = revisions.latest_version(db, manuscript["id"])
        had_text = path.exists() and bool(
            path.read_text(encoding="utf-8").strip())
        path.unlink(missing_ok=True)
        # "Restore to nonexistence" includes the attachment: `write start
        # --new` wrote that style_attachments row itself, so unwinding the
        # writeup unwrites it. Leaving it behind orphans a live reference
        # to a file that is not on disk — the exact integrity rule
        # api._validate_file exists to keep. ONLY for a created file; a
        # rewrite's attachment predates the writeup and is not its to
        # remove.
        removed = db.conn.execute(
            "DELETE FROM style_attachments WHERE manuscript_id = ? "
            "AND file = ?", (manuscript["id"], writeup["file"])).rowcount
        db.conn.commit()
        # This collect records the file_removed transition, and any concept
        # whose primary location was this file raises a `vanished` proposal.
        # That noise is the honest result — the same noise §9.4 accepts for
        # a truncate-and-rebuild.
        report = collect(db, manuscript, config, source="write-abandon")
        db.update("writeups", writeup["id"], {"status": "abandoned"})
        return {"writeup_id": writeup["id"], "restored": False,
                "deleted": True, "had_text": had_text,
                "attachment_removed": bool(removed),
                "preserved_in_version": (preserved["version_no"]
                                         if preserved else None),
                "file": writeup["file"], "collect": report}
    restored = False
    # Under whichever name the file had when the version was pinned.
    content = _version_text(db, writeup["source_version_id"],
                            writeup["file"])
    if content is not None:
        path.write_text(content, encoding="utf-8")
        restored = True
    report = collect(db, manuscript, config, source="write-abandon")
    db.update("writeups", writeup["id"], {"status": "abandoned"})
    return {"writeup_id": writeup["id"], "restored": restored,
            "deleted": False, "had_text": False,
            "attachment_removed": False,
            "preserved_in_version": None, "file": writeup["file"],
            "collect": report}


# ------------------------------------------------------------ other reads

def _catch_up(db: Database, manuscript: dict, config: dict) -> dict | None:
    """Lazy catch-up collection: state-reading entry points must never serve
    stale text. The shell has a live watcher; every other surface collects
    on read. Returns a small report when something was collected."""
    report = collect(db, manuscript, config, source="catch-up")
    if report.get("unchanged") or report.get("staged"):
        return None
    return {"version_no": report.get("version_no"),
            "transitions": report.get("transitions", []),
            "new_files": report.get("new_files", []),
            # A catch-up runs with no human present (get_briefing /
            # get_guidance) — vanished concepts and quietly-retired
            # hypotheses must reach the author here or nowhere
            # (it-258752ea91f9).
            "vanished": report.get("vanished", []),
            "hypotheses_dropped": report.get("hypotheses_dropped", [])}


def get_briefing(db: Database, manuscript: dict, since: str | None = None,
                 config: dict | None = None) -> dict:
    caught_up = _catch_up(db, manuscript, config) if config is not None else None
    briefing = build_briefing(db, manuscript["id"], since=since)
    if caught_up:
        briefing["caught_up"] = caught_up
    return briefing


def analyze(db: Database, manuscript: dict, llm: LLMClient) -> list[dict]:
    return analyze_pending(db, manuscript, llm)


def rename_document(db: Database, manuscript: dict, config: dict,
                    file: str, new_name: str, force: bool = False,
                    dry_run: bool = False) -> dict:
    """`doc rename`: rename a chapter and carry its records
    (`docs.rename_doc`). Collects first, so the text as it stood is in a
    snapshot, and after, so the rename is observed; the report is the
    carry report with that second collect's as `collect`. `dry_run`
    reports what would move and writes nothing."""
    from . import docs

    docs.check_rename(db, manuscript, file, new_name, force=force)
    if dry_run:
        return docs.rename_doc(db, manuscript, file, new_name, force=force,
                               apply=False)
    collect(db, manuscript, config, source="pre-doc-rename")
    report = docs.rename_doc(db, manuscript, file, new_name, force=force)
    report["collect"] = collect(db, manuscript, config)
    return report


def carry_tab_renames(db: Database, manuscript: dict, config: dict,
                      docs_service) -> dict:
    """`doc pull`'s first step: rename each chapter whose Doc tab the
    author retitled (`gdocs.carry_tab_renames`), and collect when one was,
    so the rename is recorded apart from the text the pull brings down.
    The caller has collected already."""
    from . import gdocs

    report = gdocs.carry_tab_renames(db, manuscript, docs_service)
    if report["renamed"]:
        report["collect"] = collect(db, manuscript, config)
    return report


def diff_versions(db: Database, manuscript: dict, older: int | None = None,
                  newer: int | None = None, file_filter: str | None = None) -> dict:
    versions = revisions.list_versions(db, manuscript["id"])
    if not versions:
        raise LookupError("no versions collected yet")
    by_no = {v["version_no"]: v for v in versions}
    for number in (older, newer):
        if number is not None and number not in by_no:
            raise LookupError(
                f"no version v{number} (have v1..v{versions[-1]['version_no']})")
    if older is not None and newer is not None:
        old_v, new_v = by_no[min(older, newer)], by_no[max(older, newer)]
    elif newer is not None or older is not None:
        number = newer if newer is not None else older
        new_v = by_no[number]
        old_v = by_no.get(number - 1)
    else:
        new_v = versions[-1]
        old_v = versions[-2] if len(versions) > 1 else None

    old_files = revisions.files_at(db, old_v["id"]) if old_v else {}
    new_files = revisions.files_at(db, new_v["id"])
    old_label = f"v{old_v['version_no']}" if old_v else "∅"
    new_label = f"v{new_v['version_no']}"
    files: dict[str, list[str]] = {}
    # A file renamed between the two versions is one document: it is
    # diffed against the text it had under its earlier name.
    from . import docs

    earlier = {name: docs.earlier_name(db, manuscript["id"], name,
                                       old_files, new_files)
               for name in new_files if name not in old_files}
    renamed_away = {was for was in earlier.values() if was}
    for name in sorted(set(old_files) | set(new_files)):
        if name in renamed_away:
            continue
        if file_filter and file_filter.lower() not in name.lower():
            continue
        was = earlier.get(name) or name
        old_text, new_text = old_files.get(was, ""), new_files.get(name, "")
        if old_text == new_text and was == name:
            continue
        files[name] = list(difflib.unified_diff(
            old_text.splitlines(), new_text.splitlines(),
            fromfile=f"{old_label}/{was}", tofile=f"{new_label}/{name}",
            lineterm="",
        ))
    return {"old": old_label, "new": new_label, "files": files}


def get_version(db: Database, manuscript: dict, version_no: int) -> dict:
    """A single collected revision snapshot, by version number: its row,
    no text (`revisions.files_at` reads that)."""
    version = revisions.version_by_number(db, manuscript["id"], version_no)
    if not version:
        last = revisions.latest_version(db, manuscript["id"])
        raise LookupError(
            f"no version v{version_no} (have v1..v{last['version_no'] if last else 0})")
    return version


def restore_version(db: Database, manuscript: dict, version_no: int, config: dict) -> dict:
    """Write a past version's files to disk and collect them as a new
    revision (MVP.md 'Deliberately deferred': history is never rewound,
    only advanced — restoration persists forward as a new snapshot)."""
    # Snapshot the current disk state FIRST: the loop below unlinks and
    # overwrites files unconditionally, and any uncollected work sitting
    # on disk would otherwise be destroyed with no recovery point
    # (BUG-2 / A1). A no-op when there is nothing uncollected.
    collect(db, manuscript, config, source=f"pre-restore:v{version_no}")
    version = get_version(db, manuscript, version_no)
    files = revisions.files_at(db, version["id"])
    root = Path(manuscript["path"])
    for name in set(read_manuscript_files(root)) - set(files):
        (root / name).unlink()
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return collect(db, manuscript, config, source=f"restore:v{version_no}")


# ----------------------------------------------------------- concept graph

def list_concepts(db: Database, manuscript: dict, include_all: bool = False) -> dict:
    mid = manuscript["id"]
    node_filter = "" if include_all else " AND status != 'retired'"
    nodes = [dict(n) for n in db.all(
        f"SELECT * FROM concept_nodes WHERE manuscript_id = ?{node_filter}", (mid,)
    )]
    edge_filter = "" if include_all else " AND ce.status NOT IN ('rejected', 'retired')"
    edges = [dict(e) for e in db.all(
        "SELECT ce.*, fn.name AS from_name, tn.name AS to_name "
        "FROM concept_edges ce "
        "JOIN concept_nodes fn ON fn.id = ce.from_node "
        "JOIN concept_nodes tn ON tn.id = ce.to_node "
        f"WHERE ce.manuscript_id = ?{edge_filter}", (mid,)
    )]
    return {"nodes": nodes, "edges": edges}




def show_concept(db: Database, manuscript: dict, name: str) -> dict:
    return cg.show_concept(db, manuscript, name)


def add_concept(db: Database, manuscript: dict, name: str,
                kind: str = "concept", notes: str | None = None) -> dict:
    return dict(cg.add_concept(db, manuscript["id"], name, kind=kind, notes=notes))


def alias_concept(db: Database, manuscript: dict, name: str,
                  aliases: list[str], remove: bool = False) -> dict:
    node = cg.get_concept(db, manuscript["id"], name)
    if not node:
        raise LookupError(f"no concept named '{name}'")
    node = dict(node)
    for alias in aliases:
        node = (cg.remove_alias(db, manuscript["id"], node, alias) if remove
                else cg.add_alias(db, manuscript["id"], node, alias))
    return {"name": node["name"], "aliases": cg.node_aliases(node)}


def style_overview(db: Database, manuscript: dict) -> dict:
    from . import styles as st

    mid = manuscript["id"]
    guides = [dict(g) for g in db.all(
        "SELECT * FROM style_guides WHERE manuscript_id = ? ORDER BY created_at", (mid,))]
    names = {g["id"]: g["name"] for g in guides}
    counts = {g["id"]: 0 for g in guides}
    counts.update({row["guide_id"]: row["n"] for row in db.all(
        "SELECT guide_id, COUNT(*) AS n FROM style_laws "
        "WHERE manuscript_id = ? AND status = 'active' AND guide_id IS NOT NULL "
        "GROUP BY guide_id",
        (mid,),
    )})
    attachments = [dict(a) for a in db.all(
        "SELECT * FROM style_attachments WHERE manuscript_id = ?", (mid,))]
    return {
        "guides": [{"id": g["id"], "name": g["name"],
                    "parent": names.get(g["parent"]),
                    "elements": counts[g["id"]]} for g in guides],
        "attachments": [{"file": a["file"], "guide": names.get(a["guide_id"])}
                        for a in attachments],
        # The default layer under every guide, with the manuscript's laws
        # that displace each (any active law naming it in `overrides`).
        "defaults": [{"id": d["id"], "aspect": d["aspect"],
                      "statement": d["statement"],
                      "displaced_by": [r["id"] for r in db.all(
                          "SELECT id, overrides FROM style_laws WHERE manuscript_id = ? "
                          "AND status = 'active' AND overrides LIKE ?",
                          (mid, f"%{d['id']}%"))
                          if d["id"] in st.overridden_ids(r["overrides"])]}
                     for d in st.default_laws(mid)],
    }


def style_show(db: Database, manuscript: dict, file: str) -> dict:
    from . import styles as st

    elements = st.effective_style(db, manuscript["id"], file)
    return {"file": file, "elements": elements,
            "rendered": st.render(db, manuscript["id"], file)}


def define_style_guide(db: Database, manuscript: dict, name: str,
                       parent: str | None = None) -> dict:
    from . import styles as st

    return dict(st.create_guide(db, manuscript["id"], name, parent_name=parent))


def _validate_file(db: Database, manuscript: dict, file: str) -> None:
    """Live references (style attachments, file-local elements) must name a
    file the manuscript directory actually contains — there is no files
    table, so integrity is enforced at the point of entry, against disk."""
    from .revisions import read_manuscript_files

    known = sorted(read_manuscript_files(Path(manuscript["path"])).keys())
    if known and file not in known:
        hint = difflib.get_close_matches(file, known, n=1)
        raise LookupError(
            f"unknown file '{file}'"
            + (f" — did you mean '{hint[0]}'?" if hint else
               f" (known: {', '.join(known)})"))


def attach_style(db: Database, manuscript: dict, file: str, guide_name: str) -> dict:
    from . import styles as st

    guide = st.get_guide(db, manuscript["id"], guide_name)
    if not guide:
        raise LookupError(f"no style guide named '{guide_name}'")
    _validate_file(db, manuscript, file)
    st.attach_file(db, manuscript["id"], file, dict(guide))
    return {"file": file, "guide": guide["name"]}


def _find_style_law(db: Database, manuscript: dict, prefix: str,
                        status_clause: str, label: str) -> dict:
    """Prefix lookup with the same ambiguity guard as _find_intent/_find_edge/
    _policy_by_prefix: a prefix matching more than one row must never let
    the caller silently act on whichever row SQLite returns first."""
    rows = db.all(
        f"SELECT * FROM style_laws WHERE manuscript_id = ? AND id LIKE ? "
        f"AND {status_clause}",
        (manuscript["id"], f"%{prefix}%"),
    )
    if not rows:
        raise LookupError(f"no {label} style element matching '{prefix}'")
    if len(rows) > 1:
        raise LookupError(f"'{prefix}' is ambiguous ({len(rows)} style laws)")
    return dict(rows[0])


def _resolve_overrides(db: Database, manuscript: dict, overrides: str) -> str:
    """`overrides` names one id (prefix) or a comma list; `default:<key>`
    names a workspace default (styles.default_laws), checked by key, and
    `lint:<code>` a lint check that is a law (lint.LAW_CHECKS), which the
    law's files are then not held to. Returns the full ids, comma-joined."""
    from . import lint as lint_mod
    from . import styles as st

    default_ids = {d["id"] for d in st.default_laws()}
    ids = []
    for part in st.overridden_ids(overrides):
        if part.startswith(st.DEFAULT_PREFIX):
            if part not in default_ids:
                raise LookupError(
                    f"no style default '{part}' (known: "
                    f"{', '.join(sorted(default_ids)) or 'none'})")
            ids.append(part)
        elif part.startswith(lint_mod.LINT_PREFIX):
            code = part[len(lint_mod.LINT_PREFIX):]
            if code not in lint_mod.LAW_CHECKS:
                raise LookupError(
                    f"no lint check '{part}' a law can displace (known: "
                    + ", ".join(lint_mod.LINT_PREFIX + c
                                for c in lint_mod.LAW_CHECKS) + ")")
            ids.append(part)
        else:
            ids.append(_find_style_law(
                db, manuscript, part, "status = 'active'", "active")["id"])
    return ",".join(ids)


def add_style_law(db: Database, manuscript: dict, aspect: str, statement: str,
                      guide_name: str | None = None, file: str | None = None,
                      notes: str | None = None,
                      overrides: str | None = None, actor: str = "cli",
                      copy_of: str | None = None) -> dict:
    from . import styles as st

    guide = None
    if guide_name:
        guide = st.get_guide(db, manuscript["id"], guide_name)
        if not guide:
            raise LookupError(f"no style guide named '{guide_name}'")
    if file is not None:
        _validate_file(db, manuscript, file)
    resolved = _resolve_overrides(db, manuscript, overrides) if overrides else None
    with db.transaction():
        row = dict(st.add_element(
            db, manuscript["id"], aspect, statement,
            guide=dict(guide) if guide else None, file=file, notes=notes,
            overrides=resolved,
        ))
        st.record_event(db, row, "add", actor,
                        {"copy_of": copy_of} if copy_of else {})
    return row


def _style_level(db: Database, row: dict) -> str:
    """Where a law sits, as the page and `style show` name it."""
    if row.get("default"):
        return "workspace default"
    if row.get("file"):
        return f"{row['file']} (file-local)"
    guide = db.one("SELECT name FROM style_guides WHERE id = ?", (row["guide_id"],))
    return guide["name"] if guide else "?"


def edit_style_law(db: Database, manuscript: dict, prefix: str,
                   statement: str | None = None, notes: str | None = None,
                   aspect: str | None = None, actor: str = "cli",
                   overrides: str | None = None) -> dict:
    """Change a law's words in place (`styles.edit_element`): same id,
    version + 1, the earlier wording in its history. `overrides` (id
    prefixes or default:<key>, comma list; "" clears) sets which inherited
    laws it displaces. A workspace default lives in
    library/style-defaults.toml and is edited there."""
    from . import styles as st

    if prefix.startswith(st.DEFAULT_PREFIX):
        raise LookupError(
            f"{prefix} is a workspace default: edit it in "
            "authorlm/library/style-defaults.toml, or add a law that "
            f"overrides it (--overrides {prefix})")
    row = _find_style_law(db, manuscript, prefix, "status != 'rejected'", "known")
    if overrides is not None and overrides.strip():
        overrides = _resolve_overrides(db, manuscript, overrides)
        if row["id"] in st.overridden_ids(overrides):
            raise ValueError("a law does not displace itself")
    return st.edit_element(db, row, actor=actor, statement=statement,
                           notes=notes, aspect=aspect, overrides=overrides)


def move_style_guide(db: Database, manuscript: dict, name: str,
                     parent_name: str, actor: str = "cli") -> dict:
    """Give a guide a new parent (`styles.move_guide`): its laws and
    files go with it; only its files' chains change."""
    from . import styles as st

    guide = st.get_guide(db, manuscript["id"], name)
    if not guide:
        raise LookupError(f"no style guide named '{name}'")
    parent = st.get_guide(db, manuscript["id"], parent_name)
    if not parent:
        raise LookupError(f"no style guide named '{parent_name}'")
    return st.move_guide(db, manuscript["id"], dict(guide), dict(parent), actor=actor)


def rename_style_guide(db: Database, manuscript: dict, name: str,
                       new_name: str, actor: str = "cli") -> dict:
    """Rename a guide (`styles.rename_guide`): same id, so its parent,
    children, attached files and laws are untouched."""
    from . import styles as st

    guide = st.get_guide(db, manuscript["id"], name)
    if not guide:
        raise LookupError(f"no style guide named '{name}'")
    return st.rename_guide(db, manuscript["id"], dict(guide), new_name, actor=actor)


def retire_style_law(db: Database, manuscript: dict, prefix: str,
                     reason: str | None = None, actor: str = "cli",
                     replaced_by: str | None = None) -> dict:
    from . import styles as st

    row = _find_style_law(db, manuscript, prefix, "status = 'active'", "active")
    if replaced_by:
        replaced_by = _find_style_law(db, manuscript, replaced_by,
                                      "status = 'active'", "active")["id"]
    st.retire_element(db, row, reason=reason, actor=actor, replaced_by=replaced_by)
    return {"id": row["id"], "statement": row["statement"], "status": "retired"}


def unretire_style_law(db: Database, manuscript: dict, prefix: str,
                       actor: str = "cli", reason: str | None = None) -> dict:
    """Put a retired law back in force, same id; its history keeps both."""
    from . import styles as st

    row = _find_style_law(db, manuscript, prefix, "status = 'retired'", "retired")
    st.unretire_element(db, row, actor=actor, reason=reason)
    return {"id": row["id"], "statement": row["statement"], "status": "active"}


def style_history(db: Database, manuscript: dict, prefix: str) -> list[dict]:
    from . import styles as st

    row = _find_style_law(db, manuscript, prefix, "1 = 1", "known")
    return st.law_history(db, manuscript["id"], row["id"])


def _style_target(db: Database, manuscript: dict, guide_name: str | None,
                  file: str | None) -> tuple[dict | None, str | None]:
    if bool(guide_name) == bool(file):
        raise ValueError("name exactly one of a guide / a file")
    if guide_name:
        guide = db.one("SELECT * FROM style_guides WHERE manuscript_id = ? "
                       "AND name = ?", (manuscript["id"], guide_name))
        if not guide:
            raise LookupError(f"no style guide named '{guide_name}'")
        return dict(guide), None
    _validate_file(db, manuscript, file)
    return None, file


def move_style_law(db: Database, manuscript: dict, prefix: str,
                       guide_name: str | None = None,
                       file: str | None = None, actor: str = "cli") -> dict:
    """Re-scope a style element to another guide or to a file (exactly
    one). The element keeps its id, status, provenance, and history."""
    from . import styles as st

    if bool(guide_name) == bool(file):
        raise ValueError("move needs exactly one of guide_name / file")
    row = _find_style_law(db, manuscript, prefix, "status != 'retired'", "live")
    guide, file = _style_target(db, manuscript, guide_name, file)
    was = _style_level(db, row)
    with db.transaction():
        db.update("style_laws", row["id"],
                  {"guide_id": guide["id"] if guide else None, "file": file})
        st.record_event(db, {**row, "file": file}, "move", actor, {
            "from": was, "to": guide["name"] if guide else f"{file} (file-local)"})
    return {"id": row["id"], "statement": row["statement"],
            "guide": guide["name"] if guide else None, "file": file}


def copy_style_law(db: Database, manuscript: dict, prefix: str,
                   guide_name: str | None = None, file: str | None = None,
                   actor: str = "cli") -> dict:
    """A new law at another level with the same aspect, statement and
    note (not its `overrides`: what it displaces depends on where it
    sits). Both laws' histories say so."""
    from . import styles as st

    row = _find_style_law(db, manuscript, prefix, "status = 'active'", "active")
    guide, file = _style_target(db, manuscript, guide_name, file)
    with db.transaction():
        new = add_style_law(db, manuscript, row["aspect"], row["statement"],
                            guide_name=guide["name"] if guide else None,
                            file=file, notes=row["notes"], actor=actor,
                            copy_of=row["id"])
        st.record_event(db, row, "copy", actor, {
            "copy": new["id"],
            "to": guide["name"] if guide else f"{file} (file-local)"})
    return {**new, "guide": guide["name"] if guide else None}


SIMILAR_AT = 0.5   # styles.similarity at or above which add warns


def similar_style_laws(db: Database, manuscript: dict, statement: str,
                       guide_name: str | None = None, file: str | None = None,
                       exclude: str | None = None) -> list[dict]:
    """Active laws at this level or an ancestor (the defaults included)
    that read like `statement`, most alike first. A warning, never a
    block: add goes ahead."""
    from . import styles as st

    mid = manuscript["id"]
    if file:
        laws = [e for e in st.effective_layers(db, mid, file)]
    else:
        guide = st.get_guide(db, mid, guide_name or "")
        if not guide:
            raise LookupError(f"no style guide named '{guide_name}'")
        chain, g, seen = [], dict(guide), set()
        while g and g["id"] not in seen:
            chain.append(g["id"])
            seen.add(g["id"])
            g = (db.one("SELECT * FROM style_guides WHERE id = ?", (g["parent"],))
                 if g["parent"] else None)
        laws = [dict(r) for gid in chain for r in db.all(
            "SELECT * FROM style_laws WHERE manuscript_id = ? AND guide_id = ? "
            "AND status = 'active' ORDER BY created_at", (mid, gid))]
        laws += st.default_laws(mid)
    out = []
    for law in laws:
        if law["id"] == exclude:
            continue
        score = st.similarity(statement, law["statement"])
        if score >= SIMILAR_AT:
            out.append({"id": law["id"], "aspect": law["aspect"],
                        "statement": law["statement"],
                        "level": _style_level(db, law),
                        "score": round(score, 2)})
    return sorted(out, key=lambda x: -x["score"])


def merge_concepts(db: Database, manuscript: dict,
                   canonical_name: str, duplicate_name: str) -> dict:
    canonical = cg.get_concept(db, manuscript["id"], canonical_name)
    if not canonical:
        raise LookupError(f"no concept named '{canonical_name}'")
    duplicate = cg.get_concept(db, manuscript["id"], duplicate_name)
    if not duplicate:
        raise LookupError(f"no concept named '{duplicate_name}'")
    result = triage_service.apply_one(
        db, manuscript, "concepts", dict(duplicate), "alias",
        {"canonical_id": canonical["id"]})
    return {key: result[key] for key in
            ("canonical", "aliases", "repointed", "dropped")}


def link_concepts(db: Database, manuscript: dict, from_name: str,
                  relation: str, to_name: str) -> dict:
    return dict(cg.link_concepts(db, manuscript["id"], from_name, relation, to_name))


def confirm_concept(db: Database, manuscript: dict, name: str,
                    kind: str | None = None) -> dict:
    node = cg.get_concept(db, manuscript["id"], name)
    if not node:
        raise LookupError(f"no concept named '{name}'")
    action = "retype" if kind and kind != node["kind"] else "keep"
    triage_service.apply_one(
        db, manuscript, "concepts", dict(node), action,
        {"kind": kind} if action == "retype" else {})
    return {"name": node["name"], "kind": kind or node["kind"]}


def retire_concept(db: Database, manuscript: dict, name: str) -> dict:
    node = cg.get_concept(db, manuscript["id"], name)
    if not node:
        raise LookupError(f"no concept named '{name}'")
    if node["status"] == "retired":
        raise ValueError(f"'{node['name']}' is already retired")
    result = triage_service.apply_one(
        db, manuscript, "concepts", dict(node), "retire")
    return {"name": node["name"], "edges_retired": result["edges_retired"]}


def _find_edge(db: Database, manuscript: dict, prefix: str) -> dict:
    rows = db.all(
        "SELECT * FROM concept_edges WHERE manuscript_id = ? AND id LIKE ?",
        (manuscript["id"], f"%{prefix}%"),
    )
    if not rows:
        raise LookupError(f"no edge matching '{prefix}'")
    if len(rows) > 1:
        raise LookupError(f"'{prefix}' is ambiguous ({len(rows)} edges)")
    return dict(rows[0])


def confirm_edge(db: Database, manuscript: dict, edge_prefix: str,
                 relation: str | None = None) -> dict:
    edge = _find_edge(db, manuscript, edge_prefix)
    action = "retype" if relation and relation != edge["relation"] else "keep"
    triage_service.apply_one(
        db, manuscript, "edges", edge, action,
        {"relation": relation} if action == "retype" else {})
    return {
        "from_name": cg.node_name(db, edge["from_node"]),
        "relation": relation or edge["relation"],
        "to_name": cg.node_name(db, edge["to_node"]),
    }


def reject_edge(db: Database, manuscript: dict, edge_prefix: str) -> dict:
    edge = _find_edge(db, manuscript, edge_prefix)
    triage_service.apply_one(db, manuscript, "edges", edge, "reject")
    return {
        "from_name": cg.node_name(db, edge["from_node"]),
        "relation": edge["relation"],
        "to_name": cg.node_name(db, edge["to_node"]),
    }


# --------------------------------------------------------------- proposals

def list_proposals(db: Database, manuscript: dict, kind: str | None = None,
                   proposal_id: str | None = None, belief: str | None = None,
                   limit: int | None = None,
                   verbose: bool = False) -> dict:
    """Open proposals plus a one-line-per-belief summary of what the screen
    folded away.

    Compact by default because the full queue is not survivable: 762 open
    proposals with full payloads serialise to ~580KB (~145K tokens), so the
    unfiltered verbose form was a tool no conversation could call. `belief`
    expands one fold — the only way contradicting evidence ever reaches a
    belief that is actively cutting (see loop.py, invariant 2)."""
    from . import loop

    mid = manuscript["id"]
    if belief:
        rows = [dict(r) for r in db.all(
            "SELECT * FROM knowledge_proposals WHERE manuscript_id = ? "
            "AND state = 'dismissed' "
            "AND json_extract(metadata, '$.law') = ?", (mid, belief))]
        return {"expanded": belief,
                "proposals": [_proposal_row(r, verbose=True) for r in rows],
                "count": len(rows)}

    rows = prop.open_proposals(db, mid)
    if proposal_id:
        rows = [r for r in rows if proposal_id in r["id"]]
        verbose = True
    if kind:
        rows = [r for r in rows if r["kind"] == kind]
    by_kind: dict[str, int] = {}
    for r in rows:
        by_kind[r["kind"]] = by_kind.get(r["kind"], 0) + 1
    # Q/note-group: several open note_update rows on the same concept are
    # ONE decision with N candidates, not N separate list entries — grouped
    # here for display only (storage, ids, and `counts.open` above all stay
    # per-row). Skipped when looking up one specific id: that lookup wants
    # exactly the row asked for, not its siblings folded in around it.
    display_rows = rows if proposal_id else prop.group_open(rows)
    shown = display_rows if limit is None else display_rows[:limit]
    folds = []
    for spec in loop.REGISTRY.values():
        if spec.table == "knowledge_proposals":
            folds.extend(loop.folded(db, mid, spec))
    return {
        "open": [_proposal_row(r, verbose) for r in shown],
        "counts": {"open": len(rows), "shown": len(shown), "by_kind": by_kind},
        "truncated": len(shown) < len(display_rows),
        "folded": folds,
    }


def reconcile_proposals(db: Database, manuscript: dict,
                        apply: bool = True) -> dict:
    """Settle proposals the world has already answered, and re-base the ones
    it has moved under. Deterministic — no LLM, no author judgment. Run this
    before anything else in the queue: it shrinks the input to every later
    stage and, more importantly, stops the survivors misreporting their own
    'current' text."""
    from . import loop

    mid = manuscript["id"]
    report = {"satisfied": [], "orphan": [], "stale": [], "live": 0,
              "by_kind": {}}
    open_rows = prop.open_proposals(db, mid)
    for spec in loop.REGISTRY.values():
        if spec.table != "knowledge_proposals":
            continue
        kind = spec.key.split("/", 1)[1]
        rows = [r for r in open_rows if r["kind"] == kind]
        if not rows:
            continue
        out = loop.reconcile_queue(db, mid, spec, rows, apply=apply)
        report["by_kind"][kind] = {
            "considered": len(rows), "satisfied": len(out["satisfied"]),
            "orphan": len(out["orphan"]), "stale": len(out["stale"]),
            "live": out["live"]}
        for key in ("satisfied", "orphan", "stale"):
            report[key].extend(out[key])
        report["live"] += out["live"]
    report["applied"] = apply
    report["still_open"] = len(prop.open_proposals(db, mid))
    return report


def screen_proposals(db: Database, manuscript: dict, llm=None,
                     on_batch=None) -> dict:
    """Run the screen over every open proposal queue, cutting what violates
    the author's active law. Nothing is cut when there is no law yet, so
    this is inert until beliefs have been earned."""
    from . import loop

    mid = manuscript["id"]
    report: dict = {"cut": [], "by_queue": {}}
    for spec in loop.REGISTRY.values():
        if spec.table != "knowledge_proposals":
            continue
        kind = spec.key.split("/", 1)[1]
        rows = [r for r in prop.open_proposals(db, mid) if r["kind"] == kind]
        cuts = loop.screen(db, mid, spec, rows, llm, on_batch=on_batch)
        report["by_queue"][spec.key] = {"considered": len(rows),
                                        "cut": len(cuts)}
        report["cut"].extend(cuts)
    report["still_open"] = len(prop.open_proposals(db, mid))
    return report


def _proposal_row(row: dict, verbose: bool = False) -> dict:
    """Compact rows keep the detail LINES but preview each one: for a
    note_update the details carry the whole current and proposed note, so an
    untruncated 'compact' listing is the full payload wearing a disguise —
    762 open proposals still serialised to 287KB with them intact."""
    summary, details = prop.describe(row)
    if verbose:
        return {**row, "summary": summary, "details": details}
    return {"id": row["id"], "kind": row["kind"], "summary": summary,
            "details": [_preview(d) for d in details]}


def resolve_proposal(db: Database, manuscript: dict, prefix: str,
                     action: str, reason: str | None = None,
                     llm=None) -> dict:
    rows = [r for r in prop.open_proposals(db, manuscript["id"]) if prefix in r["id"]]
    folded_hit = False
    if not rows:
        # A screen-folded proposal is still actionable: acting on one is the
        # ONLY event that can contradict a belief which is actively cutting,
        # so it must be reachable by id or auto-promotion is irreversible in
        # practice while looking reversible in the schema (loop.py §2).
        rows = [dict(r) for r in db.all(
            "SELECT * FROM knowledge_proposals WHERE manuscript_id = ? "
            "AND state = 'dismissed' "
            "AND json_extract(metadata, '$.by') = 'screen'",
            (manuscript["id"],)) if prefix in r["id"]]
        folded_hit = bool(rows)
    if not rows:
        raise LookupError(f"no open proposal matching '{prefix}'")
    if len(rows) > 1:
        raise LookupError(f"'{prefix}' is ambiguous ({len(rows)} proposals)")
    row = rows[0]
    if action == "accept":
        message = prop.adopt(db, manuscript["id"], row)
    elif action == "edge":
        message = prop.demote_to_edge(db, manuscript["id"], row)
    elif action == "dismiss":
        message = prop.dismiss(db, manuscript["id"], row, reason=reason)
    else:
        raise ValueError(f"unknown action '{action}' (accept|edge|dismiss)")
    result = {"message": message, "proposal_id": row["id"]}
    if llm is not None and reason:
        from . import loop

        key = f"proposals/{row['kind']}"
        if key in loop.REGISTRY:
            seeded = loop.distil_pending(db, manuscript, loop.REGISTRY[key], llm)
            if seeded and seeded.get("statement"):
                result["belief"] = {
                    "statement": seeded["statement"],
                    "status": seeded.get("status"),
                    "confidence": seeded.get("confidence")}
    if folded_hit:
        result.update(_contradict_folding_belief(db, row, action))
    return result


def _contradict_folding_belief(db: Database, row: dict, action: str) -> dict:
    """The author reached past the screen. Adopting what a belief cut is
    direct evidence against that belief; dismissing it agrees with the cut
    but is NOT counted as support, because the belief already acted — a
    belief that scored its own firings would ratchet its own confidence."""
    from . import beliefs as bel

    law_id = (loads(row.get("metadata"), {}) or {}).get("law")
    if not law_id or action == "dismiss":
        return {"folded": True}
    updated = bel.reinforce_belief(db, law_id, "rejected")
    if not updated:
        return {"folded": True}
    return {"folded": True, "contradicted": {
        "belief": law_id, "statement": updated.get("statement"),
        "confidence": updated.get("confidence"),
        "status": updated.get("status")}}


# ----------------------------------------------------------------- others

def get_plan(db: Database, manuscript: dict) -> dict:
    """The writing plan: placements for unrealized concepts from the graph
    and TOC order."""
    from .plan import build_plan

    return build_plan(db, manuscript)


def get_profile(manuscript: dict, key: str | None = None) -> dict:
    """Declared context about the project (market intelligence,
    positioning, …) from _profiles/ — author-authored reference, returned
    VERBATIM (never compacted: these are the author's words). Consult for
    positioning/audience/publisher questions; never drafting law. Without
    `key`, lists the profiles on record."""
    root = Path(manuscript["path"]) / "_profiles"
    files = sorted(root.glob("*.md")) if root.exists() else []
    if key is None:
        return {"profiles": [
            {"key": f.stem,
             "words": len(f.read_text(encoding="utf-8").split())}
            for f in files]}
    name = key if key.endswith(".md") else f"{key}.md"
    path = root / name
    if not path.exists():
        available = ", ".join(f.stem for f in files) or "none yet"
        raise LookupError(f"no profile '{key}' — available: {available}")
    return {"key": path.stem, "content": path.read_text(encoding="utf-8")}


def get_doc_links(db: Database, manuscript: dict) -> dict:
    """Google Docs link state per file: doc id, URL, and whether the file
    is currently checked out (the Doc is the working copy). Pure DB read —
    no Google credentials touched."""
    from .gdocs import doc_status

    links = {}
    for relpath, entry in doc_status(db, manuscript).items():
        if relpath.startswith("_") or not isinstance(entry, dict):
            continue
        if entry.get("doc_id"):
            links[relpath] = {
                "doc_id": entry["doc_id"],
                "url": f"https://docs.google.com/document/d/{entry['doc_id']}/edit",
                "checked_out": bool(entry.get("checked_out")),
            }
    return {"links": links,
            "checked_out": [r for r, e in links.items() if e["checked_out"]]}


def list_beliefs(db: Database, manuscript: dict) -> list[dict]:
    rows = []
    for row in db.all(
        "SELECT * FROM editorial_beliefs WHERE manuscript_id = ? "
        "AND status != 'retired' ORDER BY confidence DESC",
        (manuscript["id"],),
    ):
        rows.append({**dict(row), "questions": loads(row["outstanding_questions"], [])})
    return rows


def _belief_by_prefix(db: Database, manuscript: dict, prefix: str) -> dict:
    rows = db.all(
        "SELECT * FROM editorial_beliefs WHERE manuscript_id = ? "
        "AND status != 'retired' AND id LIKE ?",
        (manuscript["id"], f"%{prefix}%"),
    )
    if not rows:
        raise LookupError(f"no live belief matching '{prefix}'")
    if len(rows) > 1:
        raise LookupError(f"'{prefix}' is ambiguous ({len(rows)} matches)")
    return dict(rows[0])


def retire_belief(db: Database, manuscript: dict, prefix: str,
                  reason: str) -> dict:
    from . import beliefs as bel

    belief = _belief_by_prefix(db, manuscript, prefix)
    return bel.retire_belief(db, manuscript["id"], belief, reason)


def demote_belief(db: Database, manuscript: dict, prefix: str,
                  reason: str) -> dict:
    """Send a validated belief back to 'candidate' (Sponsor override,
    contradicting evidence, etc.) — not retired: the statement is not
    banned, and real future evidence can re-validate it. See
    beliefs.demote_belief for why the validated-floor grandfather (X7-13)
    cannot resurrect it on the next reinforce_belief."""
    from . import beliefs as bel

    belief = _belief_by_prefix(db, manuscript, prefix)
    if belief["status"] != "validated":
        raise ValueError(
            f"belief {belief['id'][:8]} is '{belief['status']}', not "
            "validated — nothing to demote")
    return bel.demote_belief(db, manuscript["id"], belief, reason)


def merge_beliefs(db: Database, manuscript: dict, duplicate: str,
                   canonical: str, reason: str | None = None) -> dict:
    from . import beliefs as bel

    dup = _belief_by_prefix(db, manuscript, duplicate)
    canon = _belief_by_prefix(db, manuscript, canonical)
    if dup["id"] == canon["id"]:
        raise LookupError("duplicate and canonical are the same belief")
    return bel.merge_beliefs(db, manuscript["id"], dup, canon, reason)


def convert_belief(db: Database, manuscript: dict, prefix: str, aspect: str,
                   statement: str | None = None, guide: str | None = None,
                   file: str | None = None, notes: str | None = None,
                   reason: str | None = None) -> dict:
    from . import beliefs as bel

    belief = _belief_by_prefix(db, manuscript, prefix)
    element = add_style_law(
        db, manuscript, aspect, statement or belief["statement"],
        guide_name=guide, file=file, notes=notes)
    return bel.convert_belief(db, manuscript["id"], belief, element, reason)


# ---------------------------------------- compact projections (MCP surface)
# The conversational surface pays per token; the CLI renders full rows
# itself. These projections drop row boilerplate (version, created_at,
# created_by, schema_version, metadata, manuscript_id) and keep what a
# conversation can act on: names, kinds, statuses, and the ids the
# follow-up tools need (proposal / edge resolution). Full rows remain one
# verbose=True away.

def _compact_gap(gap: dict) -> dict:
    return {"edge_id": gap["edge_id"], "text": gap["text"],
            "status": gap["status"]}


def _compact_belief(belief: dict) -> dict:
    return {"id": belief["id"], "statement": belief["statement"],
            "status": belief["status"], "confidence": belief["confidence"],
            "support": f"{belief['supporting']}+/{belief['contradicting']}-"}


def compact_collect(report: dict) -> dict:
    """Delta-only projection of a collect report: gap counts plus the
    resolved/new gaps, never the full before/after lists."""
    if "version_no" not in report:
        return report  # {"unchanged": True} or {"staged": [...]}
    out = {key: report[key] for key in (
        "version_no", "checksum", "transitions", "attached_to_episode",
        "realized", "repointed", "vanished", "hypotheses_dropped",
        "new_paragraphs", "extract_hint",
    ) if key in report}
    out["gaps"] = {"before": len(report["gaps_before"]),
                   "after": len(report["gaps_after"])}
    out["gaps_resolved"] = [_compact_gap(g) for g in report["gaps_resolved"]]
    out["gaps_new"] = [_compact_gap(g) for g in report["gaps_new"]]
    if "illustrations" in report:
        out["illustrations"] = report["illustrations"]
    if "directives" in report:
        out["directives"] = report["directives"]
    if "suggestions_stale" in report:
        out["suggestions_stale"] = report["suggestions_stale"]
    return out


# A "compact" briefing must stay readable in one MCP response even when the
# triage backlog is huge (271 unconfirmed concepts once produced a 144KB
# "compact" result — the R6.3 anti-pattern). Counts stay exact; item lists
# carry at most this many rows plus a pointer to the bulk surface.
BRIEFING_HEAD = 15


def _head(items: list, more_hint: str) -> dict:
    """Bounded head of a briefing list: exact count, first BRIEFING_HEAD
    items, and where to see the rest when truncated."""
    out = {"count": len(items), "items": items[:BRIEFING_HEAD]}
    if len(items) > BRIEFING_HEAD:
        out["more"] = f"{len(items) - BRIEFING_HEAD} more — {more_hint}"
    return out


def compact_briefing(briefing: dict) -> dict:
    """Compact projection of the session briefing: counts + a bounded head
    of actionable items, no raw rows (bulk piles live on their dedicated
    surfaces: triage, list_proposals, get_plan)."""
    from collections import Counter

    out = {"since": briefing["since"]}
    if "caught_up" in briefing:
        out["caught_up"] = briefing["caught_up"]
    if briefing.get("profiles"):
        out["profiles"] = briefing["profiles"]
    out["belief_changes"] = briefing["belief_changes"]  # built compact
    out["new_beliefs"] = [_compact_belief(p) for p in briefing["new_beliefs"]]
    out["realized_concepts"] = {
        "count": len(briefing["realized_concepts"]),
        "names": [n["name"] for n in briefing["realized_concepts"]],
    }
    out["unconfirmed_concepts"] = _head(
        [_compact_concept(n) for n in briefing["unconfirmed_concepts"]],
        "triage with 'authorlm concept triage'")
    out["proposals"] = {
        **_head([{"id": p["id"], "kind": p["kind"], "summary": p["summary"]}
                 for p in briefing["proposals"]],
                "review via list_proposals"),
        "by_kind": dict(Counter(p["kind"] for p in briefing["proposals"])),
    }
    out["inferred_edges"] = _head(
        [_compact_edge(e) for e in briefing["inferred_edges"]],
        "triage with 'authorlm concept triage --edges'")
    out["contradictions"] = [
        {"suggestion": c["suggestion"], "explanation": c["explanation"]}
        for c in briefing["contradictions"]
    ]
    out["outstanding_questions"] = briefing["outstanding_questions"]
    out["active_intents"] = [
        {"id": i["id"], "statement": i["statement"], "status": i["status"]}
        for i in briefing["active_intents"]
    ]
    # Small and always whole: an open writeup means a truncated file, and
    # a count would be useless — the agent needs the name to say it aloud.
    out["active_writeups"] = briefing["active_writeups"]
    out["focus_areas"] = _head(
        [{"name": f["node"]["name"],
          "related": [f"{r['name']} ({r['relation']})" for r in f["related"]]}
         for f in briefing["focus_areas"]],
        "full plan via get_plan")
    out["toc_unlisted"] = briefing["toc_unlisted"]
    out["learning_velocity"] = briefing["learning_velocity"]
    return out


def concept_overview(db: Database, manuscript: dict) -> dict:
    """The graph at a glance — counts by kind and status, edge count,
    recently added names — never the rows themselves. This is what an
    unscoped chat fetch gets: the full compact dump measured ~59K tokens
    on a mature graph, a third of a context window (ratified 2026-08-10:
    dumps impossible by construction; narrow with name=, file=, query=)."""
    mid = manuscript["id"]
    by_kind: dict[str, int] = {}
    by_status: dict[str, int] = {}
    for row in db.all(
            "SELECT kind, status, COUNT(*) AS n FROM concept_nodes "
            "WHERE manuscript_id = ? AND status != 'retired' "
            "GROUP BY kind, status", (mid,)):
        by_kind[row["kind"]] = by_kind.get(row["kind"], 0) + row["n"]
        by_status[row["status"]] = by_status.get(row["status"], 0) + row["n"]
    recent = [r["name"] for r in db.all(
        "SELECT name FROM concept_nodes WHERE manuscript_id = ? "
        "AND status != 'retired' ORDER BY created_at DESC LIMIT 12",
        (mid,))]
    edge_count = db.one(
        "SELECT COUNT(*) AS n FROM concept_edges WHERE manuscript_id = ? "
        "AND status NOT IN ('rejected', 'retired')", (mid,))["n"]
    return {
        "node_count": sum(by_kind.values()),
        "edge_count": edge_count,
        "by_kind": by_kind,
        "by_status": by_status,
        "recently_added": recent,
        "guidance": ("The graph is too large to list whole. Narrow with "
                     "name= (one concept, full notes), query= (name/notes/"
                     "alias match), or file= (concepts realized in an "
                     "essay)."),
    }


def scoped_concepts(db: Database, manuscript: dict,
                    file: str | None = None,
                    query: str | None = None,
                    text: str | None = None) -> dict:
    return cg.scoped_concepts(db, manuscript, file=file, query=query, text=text)


def curate_concepts(db: Database, manuscript: dict,
                    operations: list[dict]) -> dict:
    """Batch graph curation for naturally-plural moments: an operations
    array of confirm / retire / link / reject_edge / alias, applied in
    order with per-op status — one failed op never blocks the rest.
    review_suggestion is deliberately NOT batchable: per-verdict
    explanations are the evidence stream (ratified 2026-08-10)."""
    results = []
    for op in operations:
        kind = op.get("op")
        try:
            if kind == "confirm":
                out = confirm_concept(db, manuscript, op["name"],
                                      kind=op.get("kind"))
            elif kind == "retire":
                out = retire_concept(db, manuscript, op["name"])
            elif kind == "revive":
                row = db.one(
                    "SELECT * FROM concept_nodes WHERE manuscript_id = ? AND "
                    "lower(name) = lower(?) AND status = 'retired'",
                    (manuscript["id"], op["name"]))
                if not row:
                    raise LookupError(f"no retired concept named '{op['name']}'")
                out = {"name": row["name"],
                       **cg.revive_concept(db, manuscript["id"], dict(row))}
            elif kind == "link":
                out = link_concepts(db, manuscript, op["from"],
                                    op["relation"], op["to"])
            elif kind == "reject_edge":
                out = reject_edge(db, manuscript, op["edge_id"])
            elif kind == "alias":
                out = alias_concept(db, manuscript, op["name"],
                                    op.get("aliases", []),
                                    remove=bool(op.get("remove")))
            else:
                raise ValueError(f"unknown op '{kind}' — expected confirm"
                                 " | retire | link | reject_edge | alias")
            results.append({"op": kind, "ok": True, "result": out})
        except Exception as err:
            results.append({"op": kind, "ok": False, "error": str(err)})
    return {"applied": sum(1 for r in results if r["ok"]),
            "failed": sum(1 for r in results if not r["ok"]),
            "results": results}


def compact_show_concept(result: dict) -> dict:
    """Single-concept detail: the node keeps full notes (they are the
    ratified definition); only row boilerplate and edge rows compact."""
    node = dict(result["node"])
    keep = {key: node[key]
            for key in ("id", "name", "kind", "status", "introduced_in", "notes")
            if node.get(key) is not None}
    aliases = loads(node.get("aliases"), [])
    if aliases:
        keep["aliases"] = aliases
    return {"node": keep, "edges": [_compact_edge(e) for e in result["edges"]]}


def extraction_scope(db: Database, manuscript: dict, knob: dict,
                     files: list[str] | None = None, full: bool = False
                     ) -> list[tuple[str, list]]:
    """The essays a non-interactive run assembles, [(file, payloads)] in
    reading order: the named files whole, the whole book with `full`,
    else the sections changed since the extraction watermark (everything
    when there is none). Mirrors `cli._extract_scope` without its exits:
    an unknown file is a LookupError for the caller to report."""
    from . import extraction as ex
    from .structure import find_file
    from .revisions import read_manuscript_files

    on_disk = read_manuscript_files(Path(manuscript["path"]))
    if files:
        # A named file held by an active writeup (its text on disk is the
        # placeholder) has nothing to mine: dropped, never sent.
        scope = [(rel, None) for rel in (find_file(on_disk, f) for f in files)
                 if not ex.is_in_flight(on_disk.get(rel, ""))]
    elif full:
        scope = [(name, None) for name in ex.eligible_files(on_disk)]
    else:
        changed = ex.changed_units(db, manuscript, on_disk,
                                   int(knob["max_section_chars"]))
        scope = ([(name, None) for name in ex.eligible_files(on_disk)]
                 if changed is None else list(changed.items()))
    out = []
    for name, units in scope:
        payloads = ex.assemble_essay(db, manuscript, name, units=units,
                                     knob=knob)
        if payloads:
            out.append((name, payloads))
    return out


def run_extraction(db: Database, manuscript: dict, llm: LLMClient,
                   files: list[str] | None = None, full: bool = False,
                   adjudicator: str | None = None) -> dict | None:
    """The non-interactive front on `extraction.run` (the redesigned
    pipeline, docs/extraction-redesign.md) — the MCP tool's road, and the
    one a script takes. Extraction is lazy (ruling §0.9): nothing calls
    this as a side effect; the author, or the chat on their word, asks for
    a fresh graph. Incremental by default: the sections changed since the
    watermark; `files` or `full` widen it.

    The adjudicator is chosen before the first call (ruling §0.2, never
    spend unasked): `adjudicator` answers it outright, `[extraction]
    adjudicator_prompt = "default"` takes `adjudicator_model`, and with
    neither there is no one to ask here, so the run stops before any call
    and returns {"stopped": …} pointing at `authorlm extract --native`.
    {"up_to_date": True} when nothing changed. Raises ExtractionDisabled
    when either switch is off. The report is `extraction.run`'s, made
    JSON-safe (the per-essay screenings dropped) and printable by
    `extraction.render_run`."""
    from . import extraction as ex
    from . import extraction_adjudicator as adj

    config = getattr(llm, "config", None) or {}
    if not ex.extraction_enabled(config):
        raise ex.ExtractionDisabled(ex.DISABLED_MESSAGE)
    if not ex.manuscript_extraction_enabled(db, manuscript):
        raise ex.ExtractionDisabled(ex.MANUSCRIPT_DISABLED_MESSAGE)
    knob = ex.knobs(config, db, manuscript)
    essays = extraction_scope(db, manuscript, knob, files=files, full=full)
    if not essays:
        return {"up_to_date": True}
    est = adj.estimate_scope(essays, knob["proposable_relations"])
    try:
        model = adj.choose(config, knob, est, answer=adjudicator, ask=None)
    except LookupError as err:
        return {"stopped": f"{err}. Nothing was spent: run `authorlm extract "
                           "--native` to be asked, or set [extraction] "
                           "adjudicator_prompt = \"default\".",
                "essays": [name for name, _ in essays],
                "sections": est["sections"]}
    # The caller's client makes the section calls (so its usage line is
    # the run's), under `[extraction] model` when one is set.
    if knob.get("model"):
        llm.model = knob["model"]
    llm.purpose = "extraction"
    judge = adj.adjudicator_llm(config, model)
    report = ex.run(db, manuscript, essays, extract_llm=llm,
                    judge_llm=judge, knob=knob,
                    run_id=ex.new_run_id("extract"),
                    advance_watermark=not files)
    report["essays"] = [{k: v for k, v in r.items() if k != "screening"}
                        for r in report["essays"]]
    return report


# ----------------------------------------------- self-improvement tasks

def file_improvement(db: Database, title: str, evidence: str, given: str,
                     observed: str, expected: str,
                     manuscript: dict | None = None) -> dict:
    """Record a confirmed AuthorLM defect as an improvement task, stamped
    with filing-time context (Time Machine): active session, current
    manuscript version, active intent, and the source tree's git commit.
    Tool-knowledge only: never surfaces in briefings or guidance."""
    from . import improvements as imp

    session = None
    context: dict = {}
    if manuscript:
        session = ses.active_session(db, manuscript["id"])
        version = revisions.latest_version(db, manuscript["id"])
        if version:
            context["manuscript_version_id"] = version["id"]
            context["manuscript_version_no"] = version["version_no"]
        intent = db.one(
            "SELECT id FROM declared_intents WHERE manuscript_id = ? AND "
            "status = 'active' ORDER BY created_at DESC LIMIT 1",
            (manuscript["id"],))
        if intent:
            context["intent_id"] = intent["id"]
    return imp.file_task(
        db, title=title, evidence=evidence, given=given, observed=observed,
        expected=expected,
        manuscript_id=manuscript["id"] if manuscript else None,
        session_id=session["id"] if session else None,
        context=context,
    )


def list_improvements(db: Database, status: str | None = None) -> list[dict]:
    from . import improvements as imp

    return imp.list_tasks(db, status)


def improvement_bundle(db: Database, prefix: str, mark: bool = True) -> dict:
    """The self-contained fix prompt for a task; `mark` advances an open
    task to in_progress (re-emitting a bundle never regresses status)."""
    from . import improvements as imp

    task = imp.find_task(db, prefix)
    if mark and task["status"] == "open":
        imp.transition(db, task, "run")
        task = imp.find_task(db, task["id"])
    return {"task_id": task["id"], "status": task["status"],
            "bundle": imp.bundle(db, task)}


def resolve_improvement(db: Database, prefix: str, action: str,
                        note: str | None = None) -> dict:
    """propose (fixing agent: fix summary + encoded test) | close (author
    confirms) | dismiss (reason mandatory, recorded as evidence)."""
    from . import improvements as imp

    if action not in ("propose", "close", "dismiss"):
        raise ValueError(f"unknown action '{action}' (propose|close|dismiss)")
    return imp.transition(db, imp.find_task(db, prefix), action, note)


# ====================================================================
# The filter pass (docs/filter-pass-design.md)
#
# A LENS reads one essay whole and reports findings. A FILTER reads one
# essay UNIT BY UNIT and proposes an edit to each unit — one ratified
# prompt applied to every paragraph, each conditioned on what came
# before. Its output is a staged edit through the finding→edit door, not
# a guidance row.
#
# Blackboard doctrine (§15.19), the review-checklist line, answered once
# for the whole surface:
#
#  - READS are capture-consistent or pinned. Every verb takes exactly
#    ONE `summaries.capture` and hands it to the gate AND to the thing
#    the gate gates; a run additionally PINS `source_version_id` at
#    start and `filter_record` re-checks it, because the gap between
#    assembly and registration is a conversational turn the write path
#    does not have.
#  - WRITES invalidate loudly. An in-flight neighbour refuses, a drifted
#    pin refuses, a second filter's proposals on the same file warn by
#    name, a marked file is a state the bytes themselves declare, and a
#    run whose artifact class changed under it says so rather than
#    switching.
#  - ATTRIBUTION refuses rather than guessing. Verdict evidence carries
#    `episode_id = NULL`; the resolve's collect passes NO_EPISODE. A
#    filter has no goal to be filed under, so it is filed under none.
# ====================================================================

FILTER_ORIGIN = "filter"
FILTER_EVIDENCE = "filter_edit"
LENS_ORIGIN = "lens"
LENS_EVIDENCE = "lens_edit"

# A run whose proposals cover more than this share of the essay is
# almost always a PROMPT fault rather than an essay that bad. It warns
# and never blocks (§15.13): the remedy is `filter show` and an edit,
# which is the author's, and nothing here is entitled to make it.
PROMPT_FAULT_SHARE = 0.75


def _filter_capture(db: Database, manuscript: dict, file: str,
                    verb: str, checkout: bool = True
                    ) -> tuple[str, str, tuple, str]:
    """The one capture, the three in-flight/placeholder refusals, the
    file's text, and the pronunciation dictionary — shared by run,
    record, prelude, push and settle so a gate and the thing it gates
    can never read separately (§14.7's dangerous shape).

    Returns `(relpath, text, capture, dictionary_text)`.

    `checkout=False` is for exactly one caller: the DOC-mode settle.
    `_checkout_gate` refuses a file whose Doc entry is `checked_out`, and
    `write_pending_forms`'s levelling push sets that flag — so in doc
    mode the file is checked out BY DESIGN (the Doc *is* the working
    copy, which is the whole point of the mode) and the gate would
    refuse the one verb whose job is to read the Doc back. The gate is
    right for run, record, prelude, push and the local settle, and wrong
    for that one; `critique resolve` has no gate for the same reason.

    The dictionary is read HERE and nowhere else, which is the whole of
    the bend this feature puts in the blackboard doctrine (§15.22, D4).
    The capture's `texts` map is built from `reading_order`, which the
    sidecar flag removes the dictionary from, so it cannot be in the
    capture without putting the dictionary back into the reading order.
    The two alternatives — widening `summaries.capture`'s tuple arity for
    a non-prose sidecar, or pinning the dictionary to the run's version
    (which would make an accepted pronunciation invisible until the run
    ended, contradicting the Sponsor's suppression ruling) — both lost.
    What holds is the doctrine's actual requirement: ONE READ PER
    INVOCATION, with the gate and the thing it gates reading the same
    bytes."""
    from . import summaries as sums

    if checkout:
        _checkout_gate(db, manuscript, file)
    capture = sums.capture(db, manuscript)
    texts, _unlisted, inflight = capture
    rel = file if file in texts else next(
        (r for r in texts if Path(r).name == file), None)
    if rel is None:
        # Named, before the generic refusal (§15.22 §2.5 row 13). The
        # sidecar is out of the capture by construction, so the generic
        # "not in the reading order" already fires — but it reads as a
        # missing file to an author looking at the tab in their own Doc.
        structure.refuse_sidecar(Path(file).name)
        raise LookupError(
            f"'{file}' is not in the manuscript's reading order")
    if not verb.endswith("resolve"):
        # A file only the owner edits takes no new pass (toc `edits =
        # "owner"`); a resolve only carries the owner's own verdicts home.
        structure.decline_owner_edits(manuscript["path"], rel, verb)
    if rel in inflight:
        # The refusal borrows `passes.build_context`'s wording verbatim:
        # what is on disk is a placeholder, not the essay, so a filter
        # over it would propose edits to a marker.
        raise ValueError(
            f"{rel} is being rewritten right now by an active writeup — "
            f"what is on disk is a placeholder, not the essay, so a "
            f"{verb} over it would propose edits to a marker. Finish the "
            f"writeup ('write complete') or put the old essay back "
            f"('write abandon').")
    text = texts[rel]
    if is_placeholder(text):
        raise ValueError(
            f"{rel} holds only the mid-rewrite placeholder — a marker is "
            "not prose, and a filter has nothing to pass through.")
    return rel, text, capture, _dictionary_text(manuscript)


def _dictionary_text(manuscript: dict) -> str:
    """`pronunciations.md`'s bytes, or "" when the author has none yet.

    An absent file parses as an EMPTY dictionary with no error, which is
    the common first-run case and is why the file is never seeded by a
    filter path (§15.22 §2.7): an empty table materializing because a
    filter RAN is a file in the author's vault they did not ask for, and
    it immediately becomes a Doc tab, a version-history entry and a
    diff."""
    from . import pronunciations as pron

    path = Path(manuscript["path"]) / pron.FILENAME
    return path.read_text(encoding="utf-8") if path.is_file() else ""


def _cast_text(manuscript: dict) -> str:
    """`_audio/cast.md`'s bytes, or "" — read live like the dictionary,
    for a filter whose front matter declares `cast = true`."""
    from . import audio

    path = audio.audio_dir(manuscript) / audio.CAST_FILENAME
    return path.read_text(encoding="utf-8") if path.is_file() else ""


def _active_filter_run(db: Database, manuscript_id: str, name: str,
                       file: str) -> dict | None:
    row = db.one(
        "SELECT * FROM filter_runs WHERE manuscript_id = ? AND filter = ? "
        "AND file = ? AND status = 'active' ORDER BY created_at DESC LIMIT 1",
        (manuscript_id, name, file))
    return dict(row) if row else None


def _filter_run_row(db: Database, manuscript: dict, file: str,
                    name: str | None = None) -> dict:
    """The active run this verb is about. With no `name`, the file's ONE
    active run — ambiguity is refused rather than guessed at, because
    two filters on one essay is legitimate and picking one for the
    author is not."""
    mid = manuscript["id"]
    if name:
        run = _active_filter_run(db, mid, name, file)
        if run is None:
            raise LookupError(
                f"no active run of '{name}' on {file} — start one with "
                f"'filter run {name} {file}'.")
        return _touched_filter_run(db, run)
    rows = [dict(r) for r in db.all(
        "SELECT * FROM filter_runs WHERE manuscript_id = ? AND file = ? "
        "AND status = 'active' ORDER BY created_at", (mid, file))]
    if not rows:
        raise LookupError(f"no active filter run on {file}.")
    if len(rows) > 1:
        names = ", ".join(r["filter"] for r in rows)
        raise LookupError(
            f"{file} has {len(rows)} active filter runs ({names}) — name "
            "the one you mean.")
    return _touched_filter_run(db, rows[0])


# ------------------------------------------------------ the transport
#
# A filter run has a TRANSPORT: the road its accepted edits take to the
# author's eyes. `local` is the marked file in Obsidian; `doc` is the
# same `<<old>>{{new}}` forms written surgically into the essay's tab of
# the master Doc (design-filter-doc-settle §2.1).
#
# It lives in the run's `metadata` JSON, not in a column: it is new
# state on an existing row and the house idiom for that is the metadata
# blob, which needs no migration and cannot collide with an index.
# ABSENT is meaningful and is the birth value — *no transport chosen
# yet* — so a default would lie about a run that has staged and triaged
# edits and not yet decided where to read them.
#
# Frozen at the TRANSPORT VERB, not at run start (D-3): nothing between
# `filter run` and the first transport verb depends on it, and freezing
# earlier would refuse the legitimate late choice ("I have triaged
# thirty of these; I would like to read them in the Doc after all") for
# no mechanical reason. Once set it is frozen for the life of the run —
# switching is resolve-then-rerun. There is no toggle and no --mode flag
# on any verb, because a run whose forms are half in the Doc and half on
# disk is a run nobody can reason about.

def _run_mode(run: dict) -> str | None:
    """This run's chosen transport: 'local', 'doc', or None for a run
    that has not taken one yet."""
    return (loads(run.get("metadata"), {}) or {}).get("mode")


def _freeze_run_mode(db: Database, run: dict, mode: str) -> dict:
    """Record the transport, once. Returns the refreshed run row."""
    meta = loads(run.get("metadata"), {}) or {}
    meta["mode"] = mode
    payload = json.dumps(meta)
    db.update("filter_runs", run["id"], {"metadata": payload})
    return dict(run, metadata=payload)


def _touched_filter_run(db: Database, row: dict) -> dict:
    """The provenance stamp (§15.15), and the POST-touch row.

    A filter run is assembled in one chat and settled in another as the
    ORDINARY case — assembly and registration are two turns — so the
    touched-by list is not an edge case here, it is the shape of the
    work. Touch first and re-read, exactly as `_touched` does for
    writeups, so a caller's read-modify-write of `metadata` cannot
    clobber the clients list."""
    clients.touch(db, "filter_runs", row, verb=clients.current_verb())
    fresh = db.one("SELECT * FROM filter_runs WHERE id = ?", (row["id"],))
    return dict(fresh) if fresh is not None else row


def _latest_version_id(db: Database, manuscript_id: str) -> str | None:
    row = revisions.latest_version(db, manuscript_id)
    return row["id"] if row else None


def _settled_runs(db: Database, manuscript_id: str, name: str,
                  file: str) -> list[dict]:
    return [dict(r) for r in db.all(
        "SELECT * FROM filter_runs WHERE manuscript_id = ? AND filter = ? "
        "AND file = ? AND status = 'settled' ORDER BY created_at",
        (manuscript_id, name, file))]


def _run_threads(db: Database, manuscript_id: str, run: dict) -> list[dict]:
    return [dict(r) for r in db.all(
        "SELECT * FROM doc_threads WHERE manuscript_id = ? AND "
        "origin_type = ? AND file = ? AND origin_id LIKE ? "
        "ORDER BY created_at, id",
        (manuscript_id, FILTER_ORIGIN, run["file"],
         f"{run['id']}:{run['file']}:%"))]


def _run_tallies(threads: list[dict]) -> dict:
    return {
        "proposed": len(threads),
        "accepted": sum(1 for t in threads
                        if t["state"] in ("accepted", "written", "cleaned")),
        "rejected": sum(1 for t in threads
                        if t["state"] in ("rejected", "declined")),
        "open": sum(1 for t in threads if t["state"] == "proposed"),
    }


def _other_active_filters(db: Database, manuscript_id: str, rel: str,
                          name: str) -> str | None:
    """The warning a run's CREATION carries when another filter already
    has an active run on this file.

    Warn, never refuse: two filters on one essay is legitimate work, and
    refusing would be the machine deciding the author's order (§15.19
    rule 3 — invalidate loudly, never silently). Their staged edits CAN
    collide on one unit; whichever settles second then hits
    `compose_marked_text`'s drift check and refuses loudly, which is a
    safe failure rather than a silent wrong answer."""
    others = [dict(r) for r in db.all(
        "SELECT * FROM filter_runs WHERE manuscript_id = ? AND file = ? "
        "AND status = 'active' AND filter != ?", (manuscript_id, rel, name))]
    if not others:
        return None
    return (f"{', '.join(r['filter'] for r in others)} already has an "
            f"active run on {rel}. Two filters on one essay is fine, but "
            f"their edits can collide on the same unit — whichever settles "
            f"second will refuse on the drift check.")


def filter_add(manuscript: dict, name: str, text: str) -> dict:
    from . import filters as flt

    path, meta = flt.add_filter(manuscript, name, text)
    return {"name": name, "path": str(path), "class": meta["class"],
            "state": meta["state"], "prelude": meta["prelude"],
            "class_help": flt.CLASS_HELP[meta["class"]]}


def _strip_identities(manuscript: dict, rel: str, text: str) -> list[str] | None:
    """A comic strip's units as line identities (`panel#n`, hidden panels
    left out), or None for a file that is not a strip."""
    if passes.strip_hidden(manuscript["path"], rel, text) is None:
        return None
    return [f"{line['panel'] or '#' + str(line['panelIndex'])}#{line['n']}"
            for line in passes.strip_lines(manuscript["path"], rel, text)]


def _stop_moved_strip_lines(manuscript: dict, rel: str, text: str,
                            run: dict) -> None:
    """A filter run on a comic strip numbers its units by the lines shown
    when its window opened. Hiding or showing a panel since renumbers them
    without changing the text, so a reply's unit numbers would name other
    lines: stop, naming the fresh run."""
    then = (loads(run.get("metadata"), {}) or {}).get("strip_lines")
    now = _strip_identities(manuscript, rel, text)
    if then is None or now is None or then == now:
        return
    raise ValueError(
        f"{rel} is a comic strip whose shown lines changed since this run's "
        f"window opened (a panel was hidden or shown), so its unit numbers "
        f"no longer name the same lines. Nothing was staged and the cursor "
        f"did not move. Start a fresh run: 'filter run {run['filter']} {rel} "
        f"--again'.")


def filter_run(db: Database, manuscript: dict, config: dict, name: str,
               file: str, window: int | None = None,
               from_unit: int | None = None, again: bool = False,
               native: bool = False) -> dict:
    """Assemble one window's payload. **Without `--native` this makes no
    model call at all** — it prints the payload and the conversation
    drafts the reply against it.

    The flag polarity is INVERTED against `write draft --dry-run`, and
    deliberately. That flag exists because the verb was built billed and
    the ruling came later, so it now names the DEFAULT flow, which is
    backwards. `filter run` is chat-first from its first commit, so the
    zero-call behaviour needs no flag. Two verbs with opposite defaults
    is a real cost; `--dry-run` is accepted as a silent no-op alias for
    muscle memory, and the tutorial and the skill both say the
    inversion out loud."""
    from . import filters as flt
    from . import filtering as fg

    mid = manuscript["id"]
    rel, text, _capture, dictionary = _filter_capture(
        db, manuscript, file, "filter run")
    meta, body = flt.load_filter(manuscript, name)
    warnings: list[str] = []
    if marker_present(text):
        # The weaker check (§14.3's rule): the marker survived inside a
        # file that is no longer just the placeholder. Warn, never block.
        warnings.append(
            f"{rel} still carries the mid-rewrite marker line inside "
            "otherwise-real prose — the filter will see it as a unit.")

    units = passes.file_units(manuscript["path"], rel, text)
    run = _active_filter_run(db, mid, name, rel)
    if run is None and meta["class"] == "global":
        # BEFORE the row is created, deliberately: a global run whose
        # registry has never been written is not a run that has stalled,
        # it is a run that has not begun, and leaving a half-made row
        # behind would make `filter status` report one that does not
        # exist.
        raise ValueError(
            f"'{name}' is a GLOBAL filter: every unit is judged against a "
            f"frozen registry read from the whole essay, and there is no "
            f"run yet. Run 'filter prelude {name} {rel}' first.")
    if run is not None and again:
        raise ValueError(
            f"a run of '{name}' on {rel} is already active (cursor at "
            f"unit {run['cursor']} of {run['unit_count']}). '--again' "
            f"starts a fresh one, so settle this one ('filter resolve "
            f"{rel}') or drop it ('filter abandon {name} {rel}') first.")
    if run is None:
        # M1 — the identical-text refusal, the only HARD guarantee of
        # approximate idempotency (§1.6). One hash comparison against
        # the text a prior settled run produced.
        if not again:
            for prior in _settled_runs(db, mid, name, rel):
                produced = _version_text(db, prior["result_version_id"], rel)
                if produced is not None and produced == text:
                    t = _run_tallies(_run_threads(db, mid, prior))
                    raise ValueError(
                        f"{name} already ran on this exact text (run "
                        f"{prior['id'][:11]}, settled "
                        f"{(prior['created_at'] or '')[:10]}, "
                        f"{t['accepted']} accepted / {t['rejected']} "
                        f"rejected). Nothing has changed since. To look "
                        f"anyway: --again")
        collision = _other_active_filters(db, mid, rel, name)
        if collision:
            warnings.append(collision)
        # `class` is a reserved word, so the column is set by
        # subscript rather than as a keyword — and it is FROZEN here:
        # editing _filters/<name>.md mid-run cannot change a live run's
        # mechanics, it can only make the run say the artifact drifted.
        row = ko_fields("fr")
        row.update(manuscript_id=mid, filter=name, file=rel,
                   source_version_id=_latest_version_id(db, mid),
                   unit_count=len(units), cursor=0, state=None,
                   registry=None, result_version_id=None, status="active")
        row["class"] = meta["class"]
        db.insert("filter_runs", row)
        run = _touched_filter_run(db, row)
    else:
        run = _touched_filter_run(db, run)
        if run["class"] != meta["class"]:
            warnings.append(
                f"the artifact's class is now '{meta['class']}'; this run "
                f"is '{run['class']}' and will finish as one. The class is "
                f"frozen at run start so that editing _filters/{name}.md "
                f"mid-run cannot change a live run's mechanics.")
        if run["unit_count"] != len(units):
            warnings.append(
                f"{rel} had {run['unit_count']} units when this run "
                f"started and has {len(units)} now.")
        _stop_moved_strip_lines(manuscript, rel, text, run)

    if run["class"] == "global" and not (run["registry"] or "").strip():
        raise ValueError(
            f"'{name}' is a GLOBAL filter: every unit is judged against a "
            f"frozen registry read from the whole essay, and this run has "
            f"none yet. Run 'filter prelude {name} {rel}' first.")

    start = from_unit if from_unit else run["cursor"] + 1
    if not 1 <= start <= len(units):
        raise ValueError(
            f"unit {start} is out of range — {rel} has {len(units)} units.")
    span = window if window and window > 0 else len(units)
    end = min(start + span - 1, len(units))
    threads = staging.door_threads(db, mid, rel,
                                   states=("proposed", "accepted",
                                           "rejected", "written", "cleaned"),
                                   origin_type=FILTER_ORIGIN)
    run_meta = loads(run["metadata"], {})
    run_meta["window"] = [start, end]
    lines = _strip_identities(manuscript, rel, text)
    if lines is not None:
        run_meta["strip_lines"] = lines
    db.update("filter_runs", run["id"], {"metadata": json.dumps(run_meta)})
    run["metadata"] = json.dumps(run_meta)
    payload = fg.assemble(db, manuscript, run, body, units, (start, end),
                          threads, text=text, dictionary=dictionary,
                          summaries=meta.get("summaries", False),
                          profiles=meta.get("profiles") or [],
                          cast=(_cast_text(manuscript)
                                if meta.get("cast") else None))
    if (meta.get("prelude") and not loads(run["metadata"], {}).get("prelude")):
        # Optional where the registry is required (§15.22 §3.1): a run
        # whose pronunciation prelude never ran is still a correct audio
        # pass, so this is one printed line and never a refusal. The
        # global registry's hard refusal stays hard, because a global
        # unit judged against no registry is judged against nothing.
        warnings.append(
            f"'{name}' declares a {meta['prelude']} prelude and this run "
            f"has not had one. The units below are judged normally; the "
            f"prelude only proposes dictionary rows. To run it: "
            f"'filter prelude {name} {rel}'.")
    info = {"run": run, "filter": name, "file": rel, "class": run["class"],
            "window": (start, end), "unit_count": len(units),
            "payload": payload, "payload_hashes": payload.hashes,
            "payload_sizes": payload.sizes,
            "prompt_location": fg.prompt_location(),
            "warnings": warnings, "native": False}
    if not native:
        return info
    return {**info, "native": True,
            **_filter_native(db, manuscript, config, run, payload, units,
                             (start, end), body)}


def _filter_native(db: Database, manuscript: dict, config: dict, run: dict,
                   payload, units: list[str], window: tuple[int, int],
                   body: str) -> dict:
    """The billed path. Refuses when `[filtering]` is absent and names
    the chat flow, so a missing section can never make the pass
    unusable."""
    from . import filtering as fg
    from . import llm as llm_mod

    client = llm_mod.filtering_llm(config)      # refuses on [filtering]
    raw = client.complete_json_blocks(payload.system_blocks,
                                      payload.user_blocks)
    if raw is None:
        raise RuntimeError(
            "the filter model returned nothing (disabled, or the call "
            "failed). Nothing was staged and the cursor did not move — "
            f"'filter run {run['filter']} {run['file']}' with no flag "
            "prints the payload for the conversation instead.")
    result = fg.validate_reply(raw, units, window, run["class"])
    return {"reply": result, "usage_line": client.stats_line(),
            "model": client.model}


def filter_prelude(db: Database, manuscript: dict, config: dict, name: str,
                   file: str, replace: bool = False,
                   native: bool = False, reply: str | None = None) -> dict:
    """A prelude: a whole-essay pass that runs before any unit is judged
    and produces a RUN-SCOPED ARTIFACT (§15.22 §3.1).

    For a GLOBAL filter the artifact is the frozen registry every unit is
    judged against — immutable for the life of the run; `--replace`
    rewrites it and invalidates the run's cached prefix, which this says
    out loud.

    For a SEQUENTIAL filter that declares `prelude = "pronunciations"` in
    its front matter the artifact is a set of PROPOSALS on the ordinary
    queue: nothing enters block A, nothing is frozen into the run beyond
    a marker that it happened, and the essay is not touched."""
    from . import filters as flt
    from . import filtering as fg
    from . import llm as llm_mod

    mid = manuscript["id"]
    rel, text, _capture, dictionary = _filter_capture(db, manuscript, file,
                                                      "filter prelude")
    meta, body = flt.load_filter(manuscript, name)
    kind = ("registry" if meta["class"] == "global"
            else meta.get("prelude") or "")
    if not kind:
        raise ValueError(
            f"'{name}' is a {meta['class']} filter and declares no "
            f"prelude. A global filter always has one (its frozen "
            f"registry); a sequential filter has one only when its front "
            f"matter says so — add `prelude = "
            f"\"{fg.PRONUNCIATION_PRELUDE}\"` to _filters/{name}.md if "
            f"this filter should propose dictionary rows.")
    units = passes.file_units(manuscript["path"], rel, text)
    run = _active_filter_run(db, mid, name, rel)
    warnings: list[str] = []
    if run is None:
        collision = _other_active_filters(db, mid, rel, name)
        if collision:
            warnings.append(collision)
        row = ko_fields("fr")
        row.update(manuscript_id=mid, filter=name, file=rel,
                   source_version_id=_latest_version_id(db, mid),
                   unit_count=len(units), cursor=0, state=None,
                   registry=None, result_version_id=None, status="active")
        row["class"] = meta["class"]
        db.insert("filter_runs", row)
        run = _touched_filter_run(db, row)
    else:
        run = _touched_filter_run(db, run)
    if kind == fg.PRONUNCIATION_PRELUDE:
        return _pronunciation_prelude(db, manuscript, config, name, rel,
                                      text, dictionary, body, units, run,
                                      warnings, replace, native, reply,
                                      meta.get("summaries", False),
                                      meta.get("profiles") or [])
    if (run["registry"] or "").strip() and not replace:
        raise ValueError(
            f"this run already has a frozen registry ({len(run['registry'])} "
            f"characters). It is immutable for the life of the run so that "
            f"every unit is judged against the same bytes. To rewrite it — "
            f"which invalidates this run's cached prefix and re-bills it on "
            f"the native path — pass --replace.")
    group = meta.get("reading")
    shared = readings.current(db, mid, group, rel) if group else None
    if shared and not replace and reply is None:
        # The family already read this essay: copy that reading, no call,
        # so the passes cannot read the essay two ways. Edits since do not
        # refresh it; only --replace does.
        _freeze_registry(db, run, shared["registry"], shared["id"],
                         reused=True)
        return {"run": run, "filter": name, "file": rel, "payload": None,
                "prompt_location": fg.prompt_location(),
                "unit_count": len(units), "registry": shared["registry"],
                "native": False, "warnings": warnings, "replaced": False,
                "reading": {"group": group, "id": shared["id"],
                            "reused": True, "from_run": shared["run_id"]}}
    payload = fg.assemble_prelude(db, manuscript, run, body, units,
                                  text=text, dictionary=dictionary,
                                  summaries=meta.get("summaries", False),
                                  profiles=meta.get("profiles") or [])
    info = {"run": run, "filter": name, "file": rel, "payload": payload,
            "payload_hashes": payload.hashes, "payload_sizes": payload.sizes,
            "prompt_location": fg.prompt_location(), "unit_count": len(units),
            "registry": None, "native": False, "warnings": warnings}
    if reply is not None:
        registry = fg.parse_prelude(fg.reply_json(reply))
    elif native:
        client = llm_mod.filtering_llm(config)
        raw = client.complete_json_blocks(payload.system_blocks,
                                          payload.user_blocks)
        if raw is None:
            raise RuntimeError("the filter model returned nothing; the "
                               "registry was not written.")
        registry = fg.parse_prelude(raw)
        info["usage_line"] = client.stats_line()
    else:
        return info
    if not group:
        db.update("filter_runs", run["id"], {"registry": registry})
        run["registry"] = registry
        return {**info, "registry": registry, "run": run,
                "replaced": bool(replace)}
    row = readings.record(db, mid, group, rel, registry, run["id"])
    _freeze_registry(db, run, registry, row["id"], reused=False)
    return {**info, "registry": registry, "run": run,
            "replaced": bool(replace),
            "reading": {"group": group, "id": row["id"], "reused": False}}


def _freeze_registry(db: Database, run: dict, registry: str,
                     reading_id: str, reused: bool) -> None:
    """Copy the reading into the run. The run never reads the shared row
    again, so nothing recorded later can change what it judges against."""
    meta = loads(run["metadata"], {})
    meta["reading"] = {"id": reading_id, "reused": reused}
    db.update("filter_runs", run["id"],
              {"registry": registry, "metadata": json.dumps(meta)})
    run["registry"] = registry
    run["metadata"] = json.dumps(meta)


def _pronunciation_prelude(db: Database, manuscript: dict, config: dict,
                           name: str, rel: str, text: str, dictionary: str,
                           body: str, units: list[str], run: dict,
                           warnings: list[str], replace: bool,
                           native: bool, reply: str | None,
                           summaries: bool = False,
                           profiles: list[str] | None = None) -> dict:
    """The sequential prelude's artifact is a PROPOSAL SET (§15.22 §3.5).

    Nothing enters block A, nothing is frozen into the run beyond
    `metadata.prelude`, and the essay is not touched. The rows themselves
    are written by `proposals.adopt` and by nothing else — this verb only
    ASKS."""
    from . import filtering as fg
    from . import llm as llm_mod
    from . import pronunciations as pron

    mid = manuscript["id"]
    run_meta = loads(run["metadata"], {}) or {}
    if run_meta.get("prelude") and not replace:
        # The registry's refusal, word for word in shape: a second
        # prelude on the same run is refused rather than silently
        # re-asking, and `--replace` is the way through.
        prior = run_meta["prelude"]
        raise ValueError(
            f"this run already ran its pronunciation prelude "
            f"({prior.get('proposed', 0)} proposed, "
            f"{prior.get('suppressed', 0)} suppressed). To run it again — "
            f"which re-proposes only terms still absent from "
            f"{pron.FILENAME} — pass --replace.")
    payload = fg.assemble_prelude(db, manuscript, run, body, units,
                                  text=text, dictionary=dictionary,
                                  kind=fg.PRONUNCIATION_PRELUDE,
                                  summaries=summaries, profiles=profiles)
    info = {"run": run, "filter": name, "file": rel, "payload": payload,
            "payload_hashes": payload.hashes, "payload_sizes": payload.sizes,
            "prompt_location": fg.prompt_location(), "unit_count": len(units),
            "kind": fg.PRONUNCIATION_PRELUDE, "registry": None,
            "native": False, "warnings": warnings}
    if reply is not None:
        entries = fg.parse_pronunciations(fg.reply_json(reply), text,
                                          dictionary)
    elif native:
        client = llm_mod.filtering_llm(config)
        raw = client.complete_json_blocks(payload.system_blocks,
                                          payload.user_blocks)
        if raw is None:
            raise RuntimeError("the filter model returned nothing; no "
                               "pronunciation was proposed.")
        entries = fg.parse_pronunciations(raw, text, dictionary)
        info["usage_line"] = client.stats_line()
    else:
        return info

    proposed, suppressed = [], []
    for entry in entries:
        row = prop.create(
            db, mid, kind="pronunciation", target=pron.key(entry["term"]),
            payload={"name": entry["term"], "say": entry["say"],
                     "note": entry["note"], "file": rel, "filter": name},
            source="filter-prelude")
        (proposed if row else suppressed).append(entry["term"])
    run_meta["prelude"] = {"kind": fg.PRONUNCIATION_PRELUDE,
                           "at": now_iso(), "proposed": len(proposed),
                           "suppressed": len(suppressed)}
    db.update("filter_runs", run["id"], {"metadata": json.dumps(run_meta)})
    run["metadata"] = json.dumps(run_meta)
    return {**info, "native": bool(native), "run": run,
            "proposed": proposed, "suppressed": suppressed,
            "replaced": bool(replace)}


def filter_record(db: Database, manuscript: dict, config: dict,
                  file: str, reply: str, name: str | None = None) -> dict:
    """Register one window's reply. The whole reply is refused or none of
    it is: a partially admitted reply is a run whose conditioning nobody
    can reconstruct.

    The pin is re-checked HERE, not only at `filter run`: assembly and
    registration are two conversational turns, and a reply drafted
    against unit 12 cannot be staged against a unit 12 that moved."""
    from . import filtering as fg

    mid = manuscript["id"]
    rel, text, _capture, dictionary = _filter_capture(db, manuscript, file,
                                                      "filter record")
    run = _filter_run_row(db, manuscript, rel, name)
    pinned = _version_text(db, run["source_version_id"], rel)
    if pinned is not None and pinned != text:
        raise ValueError(
            f"{rel} has changed since this run pinned it, so a reply "
            f"drafted against its units cannot be staged against the text "
            f"that is there now. Nothing was staged and the cursor did not "
            f"move. Start a fresh run: 'filter run {run['filter']} {rel} "
            f"--again'.")
    units = passes.file_units(manuscript["path"], rel, text)
    _stop_moved_strip_lines(manuscript, rel, text, run)
    window = loads(run["metadata"], {}).get("window")
    if not window:
        raise ValueError(
            f"this run has no open window — 'filter run {run['filter']} "
            f"{rel}' assembles one.")
    result = fg.validate_reply(fg.reply_json(reply), units,
                               (window[0], window[1]), run["class"])
    staged = staging.stage_edits(db, mid, run["id"], rel, text,
                                 result["edits"],
                                 origin_type=FILTER_ORIGIN)
    changes = {"cursor": max(run["cursor"], window[1])}
    if result["state"] is not None:
        changes["state"] = result["state"]
    db.update("filter_runs", run["id"], changes)
    run.update(changes)
    covered = window[1] - window[0] + 1
    share = (len(result["edits"]) / covered) if covered else 0
    warnings = []
    # The one deterministic check the harness CAN make (§15.22 §1.9).
    # It WARNS and never blocks, naming every lost term and its unit: a
    # legitimate recast can drop one of two mentions, and a refusal would
    # discard the WHOLE reply for a judgment the harness is not entitled
    # to make. Supplying the list is the pass; being the editor is not.
    protected = fg.protected_terms(db, manuscript, rel, text,
                                   dictionary)["all"]
    for edit in result["edits"]:
        lost = fg.protected_loss(units[edit["n"] - 1], edit["new"], protected)
        if lost:
            warnings.append(
                f"unit {edit['n']}: the replacement drops "
                f"{', '.join(repr(t) for t in lost)} — "
                f"{'these are' if len(lost) > 1 else 'that is'} on "
                f"PROTECTED TERMS, the author's own vocabulary. Staged "
                f"anyway; the harness supplies the law, it is not the "
                f"editor. Reject it at triage if the term should stand.")
    # The deterministic prose lint, on the DELTA: a replacement answers
    # only for what it introduces, never for what the author's own unit
    # already carried. Warns, never blocks — same footing as the
    # protected-term check above.
    if result["edits"]:
        from . import lint as lint_mod
        from .structure import content_files

        corpus = lint_mod.corpus_from_files(
            content_files(read_manuscript_files(Path(manuscript["path"]))),
            exclude=rel)
        concepts = [(r["name"], r["introduced_in"]) for r in db.all(
            "SELECT name, introduced_in FROM concept_nodes WHERE "
            "manuscript_id = ? AND kind = 'concept' AND introduced_in IS "
            "NOT NULL", (mid,))]
        from . import styles as styles_mod
        law_skip = lint_mod.displaced_checks(
            styles_mod.effective_layers(db, mid, rel))
        for edit in result["edits"]:
            old_unit = units[edit["n"] - 1]
            before = lint_mod.lint_text(old_unit, corpus=corpus,
                                        concepts=concepts, this_file=rel,
                                        skip=law_skip)
            after = lint_mod.lint_text(edit["new"], corpus=corpus,
                                       concepts=concepts, this_file=rel,
                                       skip=law_skip)
            for f in lint_mod.delta(before, after).findings:
                if f.severity == "info":
                    continue
                warnings.append(
                    f"unit {edit['n']}: the replacement introduces "
                    f"{f.code} — {f.message}: «{' '.join(f.quote.split())[:140]}»")
    if covered >= 8 and share >= PROMPT_FAULT_SHARE:
        warnings.append(
            f"{len(result['edits'])} proposals on {covered} units. A "
            f"filter that fires on nearly every unit is almost always a "
            f"PROMPT fault rather than an essay that bad — read it with "
            f"'filter show {run['filter']}' and consider narrowing it. "
            f"Nothing is blocked.")
    return {"run": run, "file": rel, "window": (window[0], window[1]),
            "staged": staged, "keeps": result["keeps"],
            "state": result["state"], "warnings": warnings,
            "remaining": run["unit_count"] - run["cursor"]}


def _open_run_threads(db: Database, manuscript_id: str, rel: str,
                     states=("proposed", "accepted", "rejected")
                     ) -> list[dict]:
    """The staged edits of this file's ACTIVE runs, in staging order.

    Scoped to the active runs and NOT to the file, deliberately. A
    settled run's rejected proposals are history — they belong to block
    A's PRIOR RUNS section, where their reasons are law for the next
    run — and listing them beside a live run's would let `filter triage
    --accept 1` re-accept something the author refused a week ago,
    silently resurrecting it into this run's settle.

    With no active run the open threads on the file are still returned,
    so a proposal orphaned by an abandoned run is visible rather than
    invisible."""
    runs = [dict(r) for r in db.all(
        "SELECT * FROM filter_runs WHERE manuscript_id = ? AND file = ? "
        "AND status = 'active' ORDER BY created_at", (manuscript_id, rel))]
    rows = staging.door_threads(db, manuscript_id, rel, states=states,
                                origin_type=FILTER_ORIGIN)
    if not runs:
        return [r for r in rows if r["state"] in ("proposed", "accepted",
                                                  "written")]
    prefixes = tuple(f"{r['id']}:{rel}:" for r in runs)
    return [r for r in rows if r["origin_id"].startswith(prefixes)]


def filter_edits(db: Database, manuscript: dict, file: str) -> dict:
    """The staged filter proposals of this file's active run(s),
    numbered for triage — plus the run's TRANSPORT and how many of its
    forms are currently out.

    The transport is reported rather than acted on, and that is the
    whole of what doc mode owes chat (§5's MCP ruling): a session that
    cannot see `mode='doc'` will offer to apply what is already sitting
    in the author's Doc, and will try to triage a `written` row that
    `passes.verdict` refuses anyway."""
    rel = _resolve_relpath(manuscript, file)
    mid = manuscript["id"]
    rows = _open_run_threads(db, mid, rel)
    items = []
    for n, t in enumerate(rows, 1):
        meta = loads(t.get("metadata"), {}) or {}
        items.append({"n": n, "id": t["id"], "state": t["state"],
                      "unit": meta.get("anchor_paragraph"),
                      "old": t["proposed_old"], "new": t["proposed_new"],
                      "why": t["note"], "ref": meta.get("ref")})
    active = [dict(r) for r in db.all(
        "SELECT * FROM filter_runs WHERE manuscript_id = ? AND file = ? "
        "AND status = 'active' ORDER BY created_at", (mid, rel))]
    # PER RUN, not one collapsed value. Two filters on one essay is
    # legitimate work, and when their transports differ the collapsed
    # answer was None — which chat reads as "no transport chosen" — and
    # it suppressed the note in exactly the case that most needs it: one
    # run's forms sitting in the author's Doc while another's proposals
    # are still on the table here.
    runs = [{"filter": r["filter"], "mode": _run_mode(r),
             "forms_out": sum(1 for t in _run_threads(db, mid, r)
                              if t["state"] == "written")}
            for r in active]
    modes = {r["mode"] for r in runs}
    mode = next(iter(modes)) if len(modes) == 1 else None
    forms_out = sum(1 for t in staging.door_threads(
        db, mid, rel, states=("written",), origin_type=FILTER_ORIGIN))
    out_in_doc = [r for r in runs if r["mode"] == "doc" and r["forms_out"]]
    note = None
    if out_in_doc:
        which = ", ".join(f"{r['filter']} ({r['forms_out']})"
                          for r in out_in_doc)
        note = (f"{sum(r['forms_out'] for r in out_in_doc)} form(s) are "
                f"out in the Doc's tab for this essay — {which}. The "
                f"author resolves those THERE, and then 'authorlm filter "
                f"resolve {rel}' (CLI) reads the tab back. Do not offer "
                f"to apply them from here.")
        if len(runs) > len(out_in_doc):
            note += (" The other run(s) on this essay are on the local "
                     "road and their proposals above are still yours to "
                     "triage as usual.")
    return {"file": rel, "count": len(items), "items": items,
            "mode": mode, "runs": runs, "forms_out": forms_out,
            "transport_note": note}


def filter_triage(db: Database, manuscript: dict, file: str,
                  operations: list[dict]) -> dict:
    """The author's verdicts, in batch. One failed op never blocks the
    rest; numbers resolve against ONE snapshot of `filter_edits` order.

    A rejection's reason is stored on the thread VERBATIM as well as
    reaching evidence, because block A's PRIOR RUNS section renders it
    into the next run's CACHED layer — which is the whole of M2, the
    mechanism that stops a filter re-proposing what the author already
    refused."""
    mid = manuscript["id"]
    rel = _resolve_relpath(manuscript, file)
    snapshot = _open_run_threads(db, mid, rel)
    results = []
    for op in operations:
        token = str(op.get("item", "")).strip()
        decision = op.get("verdict")
        entry = {"item": token, "verdict": decision}
        try:
            if token.isdigit():
                n = int(token)
                if not 1 <= n <= len(snapshot):
                    raise LookupError(f"no edit {n} (there are "
                                      f"{len(snapshot)})")
                thread = snapshot[n - 1]
            else:
                hits = [t for t in snapshot if token in t["id"]]
                if len(hits) != 1:
                    raise LookupError(f"'{token}' matches {len(hits)} edits")
                thread = hits[0]
            if decision == "reject" and not op.get("reason"):
                raise ValueError(
                    "reject requires the author's verbatim reason — it is "
                    "the highest-value evidence this run produces, and the "
                    "next run of this filter reads it before it starts")
            text = (op.get("reason") if decision == "reject"
                    else op.get("text"))
            out = passes.verdict(db, mid, thread, decision, text,
                                 evidence_type=FILTER_EVIDENCE)
            if decision == "reject":
                meta = loads(thread.get("metadata"), {}) or {}
                meta["author_reason"] = op["reason"]
                db.update("doc_threads", thread["id"],
                          {"metadata": json.dumps(meta)})
            entry.update(ok=True, id=thread["id"], **out)
        except (LookupError, ValueError, KeyError) as err:
            entry.update(ok=False, error=str(err))
        results.append(entry)
    left = [t for t in _open_run_threads(db, mid, rel)
            if t["state"] == "proposed"]
    return {"file": rel, "results": results, "still_proposed": len(left)}


def _falsified_prefix(db: Database, manuscript_id: str, run: dict
                      ) -> list[dict]:
    """§1.3's derived warning. When the author rejects unit 3, every
    later unit this run proposed was drafted against a prefix that did
    not survive. Derived, never stored: one pass over the run's threads.

    Deliberately NOT automatic — re-running the tail discards the
    author's verdicts on those units, and discarding verdicts is never
    something a verb does on its own."""
    if run["class"] != "sequential":
        return []
    threads = _run_threads(db, manuscript_id, run)
    by_unit = []
    for t in threads:
        meta = loads(t.get("metadata"), {}) or {}
        by_unit.append((meta.get("anchor_paragraph") or 0, t))
    out = []
    for n, t in sorted(by_unit):
        if t["state"] not in ("rejected", "declined"):
            continue
        later = sorted(m for m, o in by_unit
                       if m > n and o["state"] not in ("withdrawn",
                                                        "rejected"))
        if later:
            out.append({"n": n, "downstream": later})
    return out


def _uncovered_units(run: dict) -> list[tuple[int, int]]:
    """Units this run never processed. An ordinary open editorial state:
    it WARNS and never blocks (§15.13), exactly as an unwritten beat and
    an unaccounted digest point do. Completion is the author's call."""
    if run["cursor"] >= run["unit_count"]:
        return []
    return [(run["cursor"] + 1, run["unit_count"])]


def _pushed_from(thread: dict) -> str:
    """The state a written thread came from, for the recovery verbs.

    `accepted` when the thread carries no record — the local road never
    writes anything else, and neither did the Doc road before untriaged
    proposals were allowed onto it. Recovering an untriaged proposal to
    `accepted` would fabricate a verdict the author never gave, which is
    exactly what `filter unmark` exists NOT to do: it undoes the
    marking, never the triage."""
    return (loads(thread.get("metadata"), {}) or {}).get(
        "pushed_from") or "accepted"


def _owning_filter(db: Database, manuscript_id: str,
                   thread: dict) -> str | None:
    """The filter whose run staged this thread, by its `origin_id`
    prefix (`{run_id}:{file}:{ordinal}`) — so a refusal can name the
    filter the author knows rather than a row id they have never seen."""
    run_id = (thread.get("origin_id") or "").split(":", 1)[0]
    row = db.one("SELECT filter FROM filter_runs WHERE id = ? AND "
                 "manuscript_id = ?", (run_id, manuscript_id))
    return row["filter"] if row else None


def _twin_warning(accepted: list[dict]) -> str | None:
    """§9.2's one informational line, when two accepted edits replace
    byte-identical paragraphs.

    Warn, never block, and never hold anything back: the Sponsor's
    ruling is push ALL, twins included, because holding twins back on the
    local road while the rest went to the Doc would split one run across
    two transports — the exact state the mode freeze exists to forbid.

    What the author needs to know is small and specific: the forms
    settle BY POSITION, so rewording either is safe, and only DELETING
    one outright can attach the decline to the twin they kept. The
    manuscript text is correct either way; it is the record of which
    they refused that goes astray (RISK-6)."""
    from . import gdocs

    groups: dict[str, list[int]] = {}
    for t in accepted:
        unit = (loads(t.get("metadata"), {}) or {}).get("anchor_paragraph")
        groups.setdefault(t["proposed_old"], []).append(unit or 0)
    twins = {old: sorted(units) for old, units in groups.items()
             if len(units) > 1 and old}
    if not twins:
        return None
    lines = []
    for old, units in twins.items():
        where = " and ".join(str(u) for u in units)
        lines.append(
            f"{len(units)} of these changes replace the same paragraph "
            f"text, word for word: «{clamp(old)}» (units {where}). "
            f"They settle by position — the first form in the Doc is the "
            f"first change — so reword either freely. The one thing to "
            f"avoid is DELETING one of them outright: your manuscript "
            f"text is never affected either way, but the record of which "
            f"of the two you turned down may attach to the other. If you "
            f"want one gone, empty its green half rather than deleting "
            f"the whole marked span.")
    return "\n".join(lines)


def filter_push(db: Database, manuscript: dict, config: dict, file: str,
                services=None, name: str | None = None) -> dict:
    """The DOC transport verb (design-filter-doc-settle §2.3): write this
    run's staged edits into the essay's tab of the master Doc as
    `<<old>>{{new}}` forms, through the same surgical writer `critique
    write` uses, and leave the local file holding the OLD text.

    **UNTRIAGED PROPOSALS GO TOO** (Sponsor-intent correction,
    2026-08-30). The first cut gated this on `state='accepted'`, keeping
    CLI triage as the verdict step and the Doc as a final-settle
    surface — so a freshly recorded run met *"nothing is accepted — 6
    proposal(s) are still awaiting your verdict"* and the author had to
    rule on every edit in the shell before they could look at any of
    them in the Doc. That is reviewing twice, and it is the opposite of
    the ruling this road was built to serve: *"We need to build in a way
    to review edits more easily… That path also has the learning loop
    built in."*

    The Doc settle IS the review, and it always was: an untouched form
    is an acceptance, a deleted one is a decline, a reworded one is a
    modified acceptance, and `record_resolution` records all three as
    evidence with no reference to what the thread's state was before it
    was written. So `proposed` and `accepted` both go out. Only an
    explicit `rejected` stays home — that verdict has already been
    given, and its reason is already evidence.

    Named `push` and not `write`: `filter write` reads as *write a filter
    artifact* and collides with `filter add`, and every refusal the
    author meets on this road already speaks the word "push". The cost,
    recorded: it is one word from `doc push`, which does something else.

    Nine steps, each of them a refusal point; the ordering is the whole
    of the safety argument, so it is spelled out rather than inferred."""
    from . import gdocs

    mid = manuscript["id"]
    # 1-3. The run's OWN state first, and ordered most-informative-first
    #      for the same reason `push_doc`'s two guards are: a second push
    #      would trip the checkout gate below, and that refusal would
    #      name `doc pull` for a checkout THIS RUN's own levelling push
    #      created. When the database knows the run has forms out, that
    #      is the refusal the author needs.
    rel = _resolve_relpath(manuscript, file)
    run = _filter_run_row(db, manuscript, rel, name)
    mode = _run_mode(run)
    if mode == "local":
        raise ValueError(
            f"this run already took the local road — its forms were "
            f"composed into {rel} on disk, and a run whose forms are half "
            f"in the Doc and half on disk is a run nobody can reason "
            f"about. Finish it ('filter resolve {rel}') and start a fresh "
            f"run if you want to read the next batch in the Doc.")
    threads = _run_threads(db, mid, run)
    already = [t for t in threads if t["state"] == "written"]
    if already:
        unmark = (f"filter unmark {rel} --force" if mode == "doc"
                  else f"filter unmark {rel}")
        raise ValueError(
            f"{len(already)} form(s) of this run are already out — "
            f"pushing again would mark a tab that still carries them. "
            f"Finalize ('filter resolve {rel}') or take them back out "
            f"('{unmark}'), then push again if you still want to.")
    # 3b. Q-1, ruled: refuse when SOMEONE ELSE's forms are already in
    #     this tab — a second filter's run, or the critique pass's.
    #     The composed drift check further down runs against LOCAL,
    #     which knows nothing about the tab, so a second push would mark
    #     a tab that already carries another producer's forms. It fails
    #     anyway — `push_doc`'s `forms_pending` refuses the levelling
    #     push from inside `write_pending_forms` — so this refusal exists
    #     to be EARLY and BY NAME rather than three functions deep.
    #
    #     ABOVE the capture, with the other DB-known refusals, for the
    #     reason given there: the first run's own levelling push checked
    #     this file out, so the checkout gate would otherwise answer
    #     first and send the author to `doc pull`, which does not help.
    mine = {t["id"] for t in threads}
    outside = [dict(r) for r in db.all(
        "SELECT * FROM doc_threads WHERE manuscript_id = ? AND file = ? "
        "AND state = 'written' ORDER BY created_at", (mid, rel))
        if r["id"] not in mine]
    if outside:
        origin = outside[0]["origin_type"]
        owner = (_owning_filter(db, mid, outside[0])
                 if origin == FILTER_ORIGIN else None)
        whose = f"'{owner}'" if owner else f"the {origin} pass"
        remedy = {FILTER_ORIGIN: f"filter resolve {rel}",
                  LENS_ORIGIN: f"lens resolve {rel}"}.get(
                      origin, f"critique resolve {rel}")
        raise ValueError(
            f"{len(outside)} form(s) from {whose} are already in {rel}'s "
            f"tab. Two producers' forms in one tab cannot be told apart "
            f"at resolve — the join is the old text, and neither settle "
            f"would know which forms were its own. Finish that one "
            f"('{remedy}') and then push this run.")
    # 4a. The one capture: the checkout gate, the three in-flight and
    #     placeholder refusals, the sidecar refusal, the file's text. The
    #     gate STAYS on this verb: staging read `old` from local, so
    #     pushing forms onto a tab whose text the author has since edited
    #     in the Doc is the drift case, and the gate names the remedy.
    #     (`critique write` carries the same gate for the same reason —
    #     its levelling push would otherwise wipe Doc-side prose.)
    _rel, _text, _capture, _dict = _filter_capture(db, manuscript, rel,
                                                   "filter push")
    # 4b. Something to push. UNTRIAGED PROPOSALS GO TOO — see the
    #     function docstring: on this road the tab is the review surface,
    #     so gating on a prior CLI verdict would make the author review
    #     twice. Only an explicit rejection stays home.
    untriaged = [t for t in threads if t["state"] == "proposed"]
    pre_accepted = [t for t in threads if t["state"] == "accepted"]
    rejected = [t for t in threads if t["state"] == "rejected"]
    pushable = [t for t in threads
                if t["state"] in ("proposed", "accepted")]
    if not pushable:
        raise LookupError(
            f"nothing on {rel} can go to the Doc"
            + (f" — all {len(rejected)} of this run's proposals are ones "
               f"you turned down." if rejected
               else " and nothing is staged."))
    warnings: list[str] = []
    # Q-3, re-read against the Sponsor's intent. The old line said the
    # untriaged proposals were NOT going to the Doc, which was the
    # defect. What the author needs now is the opposite: they are all
    # going, and what to DO in the tab is the verdict.
    if untriaged and pre_accepted:
        warnings.append(
            f"All {len(pushable)} changes go to the Doc — the "
            f"{len(pre_accepted)} you have already accepted and the "
            f"{len(untriaged)} you have not ruled on yet. The tab is the "
            f"review: leave a change alone to take it, empty its green "
            f"half to turn it down, reword it to make it yours. Every "
            f"verdict is recorded when you run 'filter resolve {rel}'.")
    if rejected:
        warnings.append(
            f"{len(rejected)} change(s) you already turned down stay "
            f"home and are not in the Doc.")
    twin_note = _twin_warning(pushable)
    if twin_note:
        warnings.append(twin_note)
    # 5. The drift check, LOCALLY, before any Doc write: a `proposed_old`
    #    that no longer matches its paragraph raises naming the unit. The
    #    composed text is DISCARDED — nothing is written to disk, ever,
    #    on this road (F-D2).
    path = Path(manuscript["path"]) / rel
    disk = path.read_text(encoding="utf-8")
    passes.compose_marked_text(disk, pushable)
    # 6. The surgical writer: a levelling push of the pristine local
    #    file, then one marked span per thread, highest anchor first,
    #    located by occurrence index, then the read-back proof.
    #
    #    The bridge is built HERE and not at the top, deliberately: every
    #    refusal above is a state refusal that costs nothing, and a verb
    #    that pops an OAuth consent window only to then tell the author
    #    their run is on the other road has spent their attention for
    #    nothing. It also keeps `tools/testbench.py` able to assert these
    #    refusals with no key, no token and no network.
    service, docs_service = _resolve_services(services, rel)
    result = gdocs.write_pending_forms(db, manuscript, rel, pushable,
                                       service, docs_service)
    # 7. Written threads advance to `written`, remembering the state they
    #    came FROM. Failed threads are simply not touched, so each keeps
    #    its own prior state — a proposal that failed to land is still a
    #    proposal, not an acceptance the author never gave.
    #
    #    `pushed_from` exists for `filter unmark`, which returns written
    #    threads to `accepted`. That was right while only accepted
    #    threads could be written; now it would invent a verdict for
    #    every untriaged proposal it took back out.
    for t in result["written"]:
        meta = loads(t.get("metadata"), {}) or {}
        meta["pushed_from"] = t["state"]
        db.update("doc_threads", t["id"],
                  {"state": "written", "metadata": json.dumps(meta)})
    # 8. The mode is recorded only if at least one form landed. A push
    #    that landed nothing has put nothing out, and stranding the run
    #    in a mode with no forms in it would refuse the local road for no
    #    reason.
    if result["written"]:
        run = _freeze_run_mode(db, run, "doc")
    return {"file": rel, "run": run, "url": result["url"],
            "written": len(result["written"]),
            "failed": [(t, why) for t, why in result["failed"]],
            "mode": _run_mode(run), "warnings": warnings,
            "local_unchanged": path.read_text(encoding="utf-8") == disk}


def _resolve_services(services, rel: str):
    """The Drive/Docs pair, built only at the moment a verb actually
    needs it.

    A callable, not two arguments, and called LAST rather than first.
    The local settle must work with no credentials at all; and every
    state refusal on the doc road — the wrong mode, forms already out, a
    checked-out file, nothing accepted, a drifted paragraph — costs
    nothing and must be reachable without a token, so that a verb never
    pops an OAuth consent window only to then refuse, and so that
    `tools/testbench.py` can assert those refusals with no key and no
    network."""
    if services is None:
        raise ValueError(
            f"{rel} needs the Google Doc bridge for this step, and none "
            f"was supplied.")
    try:
        return services()
    except ValueError as err:
        raise ValueError(
            f"{err}\nThe Doc road for {rel} needs the [gdocs] bridge. "
            f"Authorize with 'doc auth'; or, if forms are already out in "
            f"the tab, take them back with 'filter unmark {rel} --force' "
            f"— which loses any rewording you did there.") from err


def filter_resolve(db: Database, manuscript: dict, config: dict, file: str,
                  pause: bool = False, name: str | None = None,
                  services=None,
                  rulings: dict[str, str] | None = None) -> dict:
    """One verb, three halves: the threads' state chooses whether this is
    an apply or a finalize, and the RUN'S TRANSPORT chooses where the
    marked text is read from (D-2).

        filter resolve <file>            threads accepted → APPLY directly
        filter resolve <file> --pause    threads accepted → compose, stop
        filter resolve <file>            threads written  → read, finalize
                                        mode 'local' → the marked file
                                        mode 'doc'   → the essay's tab

    Direct apply is the DEFAULT: a filter's edits are mechanical and
    numerous, the triage verdict already IS the author's ruling, and
    `revise` already carries their wording when they want to change one.
    The pause is for the filter whose edits the author wants to read in
    place. Same door, same evidence, same rollback either way — and
    literally the same code: the direct apply composes the marked text
    and resolves it in one breath, without ever writing the markers to
    disk, so there is one composition routine and not two.

    The dispatch is on the run's MODE and not on `origin_type` (D-2):
    both filter roads carry `origin_type='filter'`, so `origin_type` is
    the wrong key, and a sibling verb would be larger than a branch in
    the verb that already dispatches on thread state.

    `rulings` (thread id → text, '' to decline) are rulings made on the
    Merge forms page, applied to the tab's text as if typed there before
    it is read back (doc road only).
    """
    from . import gdocs
    from . import summaries as sums

    mid = manuscript["id"]
    # The run's own state before the capture, for `filter push`'s reason:
    # in doc mode the file is checked out BY DESIGN and the gate must be
    # told not to fire (§2.4).
    rel = _resolve_relpath(manuscript, file)
    run = _filter_run_row(db, manuscript, rel, name)
    mode = _run_mode(run)
    _rel, _text, _capture, _dict = _filter_capture(
        db, manuscript, rel, "filter resolve", checkout=(mode != "doc"))
    path = Path(manuscript["path"]) / rel
    written = [t for t in _run_threads(db, mid, run)
               if t["state"] == "written"]
    warnings: list[str] = []
    if rulings and mode != "doc":
        raise ValueError(
            f"rulings come from the Doc's forms, and this run on {rel} "
            f"did not put its forms in the Doc.")
    if mode == "doc" and pause:
        raise ValueError(
            f"this run put its forms in the Doc — 'filter push {rel}' "
            f"already chose that road, and --pause would mark the local "
            f"file as well, leaving one run's forms in two places. "
            f"Finalize with 'filter resolve {rel}' (no flag), which reads "
            f"the tab back, or take the forms out of the Doc with "
            f"'filter unmark {rel} --force'.")

    if written:
        if pause:
            raise ValueError(
                f"{rel} is already marked — {len(written)} form(s) are "
                f"written into the file and the author's post-edits are "
                f"in them. Finalize with 'filter resolve {rel}' (no flag), "
                f"or put the original text back with 'filter unmark "
                f"{rel}'.")
        if mode == "doc":
            # The DOC road. The authoritative marked text is the TAB's —
            # `pull_doc` runs `strip_pending` on incoming text before
            # writing it, so a pull of a tab carrying forms writes the
            # pre-edit text and discards every {{new}} half INCLUDING the
            # author's rewordings. A settle that read the pulled local
            # file would find no forms, resolve nothing, and decline
            # every thread (D-1). `doc pull` is not part of this flow and
            # is harmless if it happens (§2.6).
            service, docs_service = _resolve_services(services, rel)
            fetched = gdocs.tab_marked_markdown(db, manuscript, rel,
                                                service, docs_service)
            if fetched["state"] == "missing":
                raise LookupError(
                    f"'{rel}' has no matching section in the master Doc "
                    f"export — the tab this run's forms were written to "
                    f"is gone. 'doc push {rel}' rebuilds it from the "
                    f"local file, which still holds the old text.")
            if fetched["state"] == "conflict":
                raise ValueError(
                    f"'{rel}' changed both locally and in the Doc since "
                    f"the last sync — the resolve refuses to guess which "
                    f"wins. Compare the local file against the Doc tab by "
                    f"hand, then re-run 'filter resolve {rel}'.")
            warnings.extend(fetched["marker_warnings"])
            marked = fetched["marked"]
            if rulings:
                marked, _order = rule_forms_in_marked(
                    marked, written, rulings,
                    foreign_records(db, mid, rel, written))
            # An emptied green half is a decline (the filter road's
            # standing semantics), not a rewording to nothing.
            marked = restore_emptied_forms(marked, written)
            return _filter_finalize(db, manuscript, config, run, rel, path,
                                    warnings, marked_doc=marked)
        if mode is None:
            # A run paused before the transport existed: its forms are in
            # the bytes on disk, so the road it took was the local one.
            run = _freeze_run_mode(db, run, "local")
        return _filter_finalize(db, manuscript, config, run, rel, path,
                                warnings)

    accepted = [t for t in _run_threads(db, mid, run)
                if t["state"] == "accepted"]
    if not accepted:
        open_now = [t for t in _run_threads(db, mid, run)
                    if t["state"] == "proposed"]
        raise LookupError(
            f"nothing is accepted on {rel}"
            + (f" — {len(open_now)} proposal(s) are still awaiting your "
               f"verdict ('filter edits {rel}')." if open_now
               else " and nothing is staged."))
    # The transport is chosen HERE, by taking it: this is the local
    # road, and from now on the run says so (§2.1).
    if mode is None:
        run = _freeze_run_mode(db, run, "local")
    # The file's OWN bytes, read directly: the resolve code owns the
    # pending-change grammar, and it is the only code in the system that
    # is allowed to see markers.
    disk = path.read_text(encoding="utf-8")
    marked = staging.mark_local(path, disk, accepted) if pause else \
        passes.compose_marked_text(disk, accepted)
    for t in accepted:
        db.update("doc_threads", t["id"], {"state": "written"})
    if pause:
        # The read-back assertion: the forms must be present VERBATIM in
        # the bytes we just wrote, or the mark is undone and the resolve
        # refuses. Nothing is left half-marked.
        back = path.read_text(encoding="utf-8")
        if back != marked:
            staging.unmark(path)
            for t in accepted:
                db.update("doc_threads", t["id"], {"state": "accepted"})
            raise RuntimeError(
                f"{rel} did not read back as it was written — the mark was "
                "undone and nothing was changed.")
        return {"run": run, "file": rel, "paused": True,
                "forms": len(accepted), "warnings": warnings,
                "path": str(path)}
    # Direct apply: resolve the composed text without it ever touching
    # the disk. `_filter_finalize` reads the file, so hand it the marked
    # text through the same door by writing it first and finalizing at
    # once — the file is marked for the duration of one function call
    # and every guard in the system already covers that state.
    path.write_text(marked, encoding="utf-8")
    return _filter_finalize(db, manuscript, config, run, rel, path,
                            warnings, direct=True)


def _filter_finalize(db: Database, manuscript: dict, config: dict, run: dict,
                     rel: str, path: Path, warnings: list[str],
                     direct: bool = False,
                     marked_doc: str | None = None) -> dict:
    """Read the marked text back, record the resolution, write the final
    text, collect under NO episode, rebuild the summary.

    ONE thing differs between the transports and it is where the marked
    text comes from: `marked_doc` is the tab's export on the doc road and
    None on the local road, where the file's own bytes are read. From
    `diffs` onward the two roads are literally the same code — same
    `final_text_from_marked`, same `record_resolution`, same
    `filter_edit` evidence with `episode_id = NULL`, same NO_EPISODE
    collect, same summary rebuild."""
    from . import gdocs
    from . import summaries as sums

    mid = manuscript["id"]
    # Snapshot whatever is on disk right now BEFORE it is overwritten —
    # including any local edit made outside this flow. Ambient by
    # declaration: that work predates the resolve and is the author's own.
    # (Under the canonicalization the marked bytes read as the essay, so
    # this is a no-op unless there is a real uncollected edit.)
    with contextlib.redirect_stdout(io.StringIO()):
        collect(db, manuscript, config, source="pre-filter-settle")
    if marked_doc is None:
        final, forms, diffs = staging.resolve_local(
            db, mid, rel, path, origin_type=FILTER_ORIGIN,
            evidence_type=FILTER_EVIDENCE)
    else:
        written = staging.door_threads(db, mid, rel, states=("written",),
                                       origin_type=FILTER_ORIGIN)
        # kinds=("replace",) on BOTH roads, for the same reason: an
        # unmatched insertion form collapses to its old half, which for
        # an insertion is the empty string — so a resolve that looked at
        # bare `{{…}}` would DELETE an author's `{{title}}` from the
        # finished essay. In the tab that `{{title}}` arrived from the
        # author's own file through `push_doc`, so the hazard is real
        # there too. A filter never stages an insertion.
        final, forms = passes.final_text_from_marked(
            marked_doc, written=written, kinds=("replace",),
            local=path.read_text(encoding="utf-8"))
        diffs = passes.record_resolution(db, mid, rel, forms,
                                         origin_type=FILTER_ORIGIN,
                                         evidence_type=FILTER_EVIDENCE,
                                         final_text=final)
    normalized = gdocs._write_resolved_text(path, Path(manuscript["path"]), final)

    # NO episode (§1.8). Hygiene work has no goal to be filed under, and
    # `episode=None` would file it against whatever the author happens to
    # have open — which is exactly §15.17's mis-attribution.
    with contextlib.redirect_stdout(io.StringIO()):
        collect(db, manuscript, config, source="filter-settle",
                episode=NO_EPISODE)
    result_version = _latest_version_id(db, mid)
    db.update("filter_runs", run["id"],
              {"status": "settled", "result_version_id": result_version})
    run = dict(run, status="settled", result_version_id=result_version)

    for span in _uncovered_units(run):
        warnings.append(
            f"units {span[0]}–{span[1]} of {run['unit_count']} were never "
            f"processed by this run. That is an ordinary open state, not "
            f"an error — nothing is blocked.")
    falsified = _falsified_prefix(db, mid, run)

    summary = {"rebuilt": False, "error": None, "usage": None}
    llms = sums.clients(config)
    if llms["essay"].enabled:
        try:
            sums.rebuild_one(db, manuscript, rel, llms)
            summary.update(rebuilt=True, usage=sums.stats_lines(llms))
        except Exception as err:                        # noqa: BLE001
            summary["error"] = str(err)
    # The learnings duty, on BOTH transports — the half of the loop that
    # had never fired for a filter (§1.2). It costs a resolve a SECOND
    # model call where the filter design claimed one, on the general tier
    # rather than the cheap one, and only when the author reworded at
    # least two proposals. It fails soft.
    candidate = passes.settle_learnings(db, manuscript, diffs, config)
    # The honest tallies: `forms` counts only the marker-intact forms the
    # settle read back, which undercounts a hand-resolved tab
    # (it-4c5a8038c304) — the thread states carry the truth.
    states = [t["state"] for t in _run_threads(db, mid, run)]
    return {"run": run, "file": rel, "paused": False, "direct": direct,
            "accepted": states.count("cleaned"),
            "declined": states.count("declined"),
            "forms": len(forms), "diffs": diffs, "final": normalized,
            "warnings": warnings, "falsified_prefix": falsified,
            "summary": summary, "result_version_id": result_version,
            "pattern_candidate": candidate, "mode": _run_mode(run),
            # Q-2's default, matching `critique resolve` exactly: the
            # settle does NOT re-push. A settle that pushes is a resolve
            # that can fail halfway on the network after the evidence is
            # recorded — so the tab keeps showing the marks until the
            # author's next ordinary `doc push`, and the verb says so.
            #
            # Keyed on whether THIS settle actually read forms back out
            # of the tab, not on the run's mode. A doc-mode run whose
            # forms were taken back by `filter unmark --force` settles
            # locally against a tab that verb just rebuilt CLEAN; telling
            # the author it still shows struck-and-green text sends them
            # to look at marks that are not there.
            "tab_still_marked": marked_doc is not None}


def _file_run_mode(db: Database, manuscript_id: str, rel: str) -> str | None:
    """The transport of the most recent run on this file that took one.
    `filter unmark` and `filter rollback` are FILE-scoped verbs — they
    exist to recover a state the bytes or the rows describe — so they
    ask the file, not a named run."""
    for row in db.all(
            "SELECT * FROM filter_runs WHERE manuscript_id = ? AND file = ? "
            "ORDER BY created_at DESC", (manuscript_id, rel)):
        mode = _run_mode(dict(row))
        if mode:
            return mode
    return None


def lens_push(db: Database, manuscript: dict, config: dict, file: str,
              services=None, supersede: bool = False) -> dict:
    """The lens door's DOC transport (filter-pass design §7.2, built
    2026-08-31): write the staged lens edits for this file into its tab
    as `<<old>>{{new}}` forms — the same surgical writer, the same
    review contract as `filter push`: the tab IS the review, untriaged
    proposals go too, only explicit rejections stay home.

    Deliberately run-less: lens edits are file-scoped door threads with
    no run row, no transport freeze, no unit coverage — the door's own
    state machine (proposed → written → cleaned/declined) is the whole
    of their lifecycle."""
    from . import gdocs

    mid = manuscript["id"]
    rel = _resolve_relpath(manuscript, file)
    threads = staging.door_threads(
        db, mid, rel, states=("proposed", "accepted", "rejected", "written"),
        origin_type=LENS_ORIGIN)
    from . import lenses as _lenses
    # Forms already out cannot be joined: writing new forms rebuilds the
    # tab, and a rebuild wipes any rewording the author typed inside the
    # old ones. Two exits, named; `supersede` is the author's choice.
    already = [t for t in threads if t["state"] == "written"]
    if already and not supersede:
        raise ValueError(
            f"{len(already)} lens form(s) are already out in {rel}'s tab. "
            f"Either rule on them there and 'lens resolve {rel}', or "
            f"'lens push {rel} --supersede' to withdraw them (their forms "
            f"leave the tab, which is rebuilt from the file; any rewording "
            f"you typed inside them is lost) and push the new ones.")
    if already:
        for t in already:
            meta = loads(t.get("metadata"), {}) or {}
            meta["superseded"] = True
            db.update("doc_threads", t["id"],
                      {"state": "withdrawn", "metadata": json.dumps(meta)})
        service, docs_service = _resolve_services(services, rel)
        gdocs.push_doc(db, manuscript, rel, service=service,
                       docs_service=docs_service)
    # A push (or a rebuild) leaves the file checked out to the Doc; the
    # next push clears that by pulling the tab down, which is the
    # standing protocol and brings any Doc-side edit with it.
    if (gdocs.doc_status(db, manuscript).get(rel) or {}).get("checked_out"):
        service, docs_service = _resolve_services(services, rel)
        gdocs.level_from_doc(db, manuscript, rel, service, docs_service)
    threads = [t for t in threads if t["state"] != "withdrawn"]
    mine = {t["id"] for t in threads}
    outside = [dict(r) for r in db.all(
        "SELECT * FROM doc_threads WHERE manuscript_id = ? AND file = ? "
        "AND state = 'written' ORDER BY created_at", (mid, rel))
        if r["id"] not in mine]
    if outside:
        origin = outside[0]["origin_type"]
        owner = (_owning_filter(db, mid, outside[0])
                 if origin == FILTER_ORIGIN else None)
        whose = f"'{owner}'" if owner else f"the {origin} pass"
        remedy = {FILTER_ORIGIN: f"filter resolve {rel}"}.get(
            origin, f"critique resolve {rel}")
        raise ValueError(
            f"{len(outside)} form(s) from {whose} are already in {rel}'s "
            f"tab. Two producers' forms in one tab cannot be told apart "
            f"at resolve — finish that one ('{remedy}') and then push.")
    _filter_capture(db, manuscript, rel, "lens push")
    pushable = [t for t in threads if t["state"] in ("proposed", "accepted")]
    rejected = [t for t in threads if t["state"] == "rejected"]
    if not pushable:
        raise LookupError(
            f"no staged lens edits on {rel} can go to the Doc"
            + (f" — all {len(rejected)} were turned down." if rejected
               else " — a lens finding stages an edit only when it "
                    "carries a `replacement`."))
    warnings: list[str] = []
    if already:
        warnings.append(f"{len(already)} lens form(s) already out were "
                        f"withdrawn (superseded) and the tab rebuilt first.")
    path = Path(manuscript["path"]) / rel
    disk = path.read_text(encoding="utf-8")
    # A form whose old text is no longer in the file (the paragraph was
    # rewritten by an accepted form or by the author) can never land:
    # it goes STALE, its finding left as it is, instead of being retried
    # on every push.
    fresh, stale = [], []
    for t in pushable:
        if t["proposed_old"] in disk:
            fresh.append(t)
        else:
            meta = loads(t.get("metadata"), {}) or {}
            meta["stale_reason"] = "old text no longer in the file"
            db.update("doc_threads", t["id"],
                      {"state": "stale", "metadata": json.dumps(meta)})
            stale.append(t)
    if stale:
        warnings.append(f"{len(stale)} staged form(s) went stale: the "
                        f"paragraph they rewrote has since changed.")
    pushable, deferred = _lenses.one_per_unit(fresh)
    if not pushable:
        raise LookupError(f"no staged lens edit on {rel} can go to the Doc "
                          f"now: {len(stale)} went stale, {len(deferred)} "
                          f"deferred.")
    if deferred:
        warnings.append(
            f"{len(deferred)} form(s) rewrite a paragraph another form "
            f"already claims; they stay staged and go in the next push "
            f"after 'lens resolve {rel}'.")
    warnings.append(
        f"All {len(pushable)} lens change(s) go to the Doc. The tab is "
        f"the review: leave a change alone to take it, empty its green "
        f"half (or restore the old text) to turn it down, reword it to "
        f"make it yours. Every verdict is recorded at "
        f"'lens resolve {rel}'.")
    if rejected:
        warnings.append(f"{len(rejected)} change(s) already turned down "
                        f"stay home.")
    twin_note = _twin_warning(pushable)
    if twin_note:
        warnings.append(twin_note)
    passes.compose_marked_text(disk, pushable)
    service, docs_service = _resolve_services(services, rel)
    result = gdocs.write_pending_forms(db, manuscript, rel, pushable,
                                       service, docs_service)
    for t in result["written"]:
        meta = loads(t.get("metadata"), {}) or {}
        meta["pushed_from"] = t["state"]
        db.update("doc_threads", t["id"],
                  {"state": "written", "metadata": json.dumps(meta)})
    return {"file": rel, "url": result["url"],
            "written": len(result["written"]),
            "failed": [(t, why) for t, why in result["failed"]],
            "warnings": warnings,
            "local_unchanged": path.read_text(encoding="utf-8") == disk}


def morph_push(db: Database, manuscript: dict, config: dict, file: str,
               services=None, supersede: bool = False) -> dict:
    """Morph's own DOC transport — `lens_push`'s pattern, for
    `origin_type=morph.MORPH_ORIGIN` (design: `docs/morph-design.md`
    §10, the one gap that blocked testing morph end to end: detection
    and local staging worked, nothing pushed the result into the actual
    tab). Deliberately close to `lens_push` rather than a fresh design —
    the door threads morph stages (`findings.store_findings`) are the
    same shape lens's are, replace and judgment-insertion alike, so the
    same staleness/one-per-unit/collision handling applies unchanged."""
    from . import gdocs
    from . import lenses as _lenses
    from . import morph as _morph

    mid = manuscript["id"]
    rel = _resolve_relpath(manuscript, file)
    threads = staging.door_threads(
        db, mid, rel, states=("proposed", "accepted", "rejected", "written"),
        origin_type=_morph.MORPH_ORIGIN)
    already = [t for t in threads if t["state"] == "written"]
    if already and not supersede:
        raise ValueError(
            f"{len(already)} morph form(s) are already out in {rel}'s tab. "
            f"Either rule on them there and 'morph resolve {rel}', or "
            f"'morph push {rel} --supersede' to withdraw them (their forms "
            f"leave the tab, which is rebuilt from the file; any rewording "
            f"you typed inside them is lost) and push the new ones.")
    if already:
        for t in already:
            meta = loads(t.get("metadata"), {}) or {}
            meta["superseded"] = True
            db.update("doc_threads", t["id"],
                      {"state": "withdrawn", "metadata": json.dumps(meta)})
        service, docs_service = _resolve_services(services, rel)
        gdocs.push_doc(db, manuscript, rel, service=service,
                       docs_service=docs_service)
    if (gdocs.doc_status(db, manuscript).get(rel) or {}).get("checked_out"):
        service, docs_service = _resolve_services(services, rel)
        gdocs.level_from_doc(db, manuscript, rel, service, docs_service)
    threads = [t for t in threads if t["state"] != "withdrawn"]
    mine = {t["id"] for t in threads}
    outside = [dict(r) for r in db.all(
        "SELECT * FROM doc_threads WHERE manuscript_id = ? AND file = ? "
        "AND state = 'written' ORDER BY created_at", (mid, rel))
        if r["id"] not in mine]
    if outside:
        origin = outside[0]["origin_type"]
        owner = (_owning_filter(db, mid, outside[0])
                 if origin == FILTER_ORIGIN else None)
        whose = f"'{owner}'" if owner else f"the {origin} pass"
        remedy = {FILTER_ORIGIN: f"filter resolve {rel}",
                  LENS_ORIGIN: f"lens resolve {rel}",
                  _morph.MORPH_ORIGIN: f"morph resolve {rel}"}.get(
            origin, f"critique resolve {rel}")
        raise ValueError(
            f"{len(outside)} form(s) from {whose} are already in {rel}'s "
            f"tab. Two producers' forms in one tab cannot be told apart "
            f"at resolve — finish that one ('{remedy}') and then push.")
    _filter_capture(db, manuscript, rel, "morph push")
    pushable = [t for t in threads if t["state"] in ("proposed", "accepted")]
    rejected = [t for t in threads if t["state"] == "rejected"]
    if not pushable:
        raise LookupError(
            f"no staged morph edits on {rel} can go to the Doc"
            + (f" — all {len(rejected)} were turned down." if rejected
               else " — a morph finding stages an edit only when it "
                    "carries a `replacement` or a `judgment`."))
    warnings: list[str] = []
    if already:
        warnings.append(f"{len(already)} morph form(s) already out were "
                        f"withdrawn (superseded) and the tab rebuilt first.")
    path = Path(manuscript["path"]) / rel
    disk = path.read_text(encoding="utf-8")
    fresh, stale = [], []
    for t in pushable:
        # A judgment-insertion form has no `proposed_old` to find in the
        # file (design §2 / the 2026-09-27 insertion fix) — it's staged
        # against a unit, not a span, so it can't go stale the way a
        # replace can; only replace forms need the "is the old text
        # still there" check.
        if not t["proposed_old"] or t["proposed_old"] in disk:
            fresh.append(t)
        else:
            meta = loads(t.get("metadata"), {}) or {}
            meta["stale_reason"] = "old text no longer in the file"
            db.update("doc_threads", t["id"],
                      {"state": "stale", "metadata": json.dumps(meta)})
            stale.append(t)
    if stale:
        warnings.append(f"{len(stale)} staged form(s) went stale: the "
                        f"paragraph they rewrote has since changed.")
    pushable, deferred = _lenses.one_per_unit(fresh)
    if not pushable:
        raise LookupError(f"no staged morph edit on {rel} can go to the Doc "
                          f"now: {len(stale)} went stale, {len(deferred)} "
                          f"deferred.")
    if deferred:
        warnings.append(
            f"{len(deferred)} form(s) rewrite a paragraph another form "
            f"already claims; they stay staged and go in the next push "
            f"after 'morph resolve {rel}'.")
    warnings.append(
        f"All {len(pushable)} morph change(s) go to the Doc. The tab is "
        f"the review: leave a change alone to take it, empty its green "
        f"half (or restore the old text) to turn it down, reword it to "
        f"make it yours. Every verdict is recorded at "
        f"'morph resolve {rel}'.")
    if rejected:
        warnings.append(f"{len(rejected)} change(s) already turned down "
                        f"stay home.")
    twin_note = _twin_warning([t for t in pushable if t["proposed_old"]])
    if twin_note:
        warnings.append(twin_note)
    passes.compose_marked_text(disk, pushable)
    service, docs_service = _resolve_services(services, rel)
    result = gdocs.write_pending_forms(db, manuscript, rel, pushable,
                                       service, docs_service)
    for t in result["written"]:
        meta = loads(t.get("metadata"), {}) or {}
        meta["pushed_from"] = t["state"]
        db.update("doc_threads", t["id"],
                  {"state": "written", "metadata": json.dumps(meta)})
    return {"file": rel, "url": result["url"],
            "written": len(result["written"]),
            "failed": [(t, why) for t, why in result["failed"]],
            "warnings": warnings,
            "local_unchanged": path.read_text(encoding="utf-8") == disk}


def morph_resolve(db: Database, manuscript: dict, config: dict, file: str,
                  services=None) -> dict:
    """Read the tab back and finalize the morph forms — `lens_resolve`'s
    pattern, `origin_type`/`kind` swapped to morph's own (design:
    `docs/morph-design.md` §10). The mechanics are identical because the
    forms are the identical shape: judgment tags are insertions ruled by
    presence, replace forms are ruled by their old/new text, and both
    settle through the same `<<old>>{{new}}` tab either producer uses."""
    from . import gdocs
    from . import lenses as _lenses
    from . import morph as _morph
    from . import summaries as sums
    mid = manuscript["id"]
    rel = _resolve_relpath(manuscript, file)
    written = staging.door_threads(db, mid, rel, states=("written",),
                                   origin_type=_morph.MORPH_ORIGIN)
    if not written:
        raise LookupError(
            f"no morph forms are out in {rel} — 'morph push {rel}' writes "
            f"the staged morph edits into its tab.")
    # checkout=False for the reason filter_resolve's/lens_resolve's doc
    # branch gives: the push's own levelling write checked the file out
    # BY DESIGN.
    _filter_capture(db, manuscript, rel, "morph resolve", checkout=False)
    service, docs_service = _resolve_services(services, rel)
    fetched = gdocs.tab_marked_markdown(db, manuscript, rel,
                                        service, docs_service)
    if fetched["state"] == "missing":
        raise LookupError(
            f"'{rel}' has no matching section in the master Doc export — "
            f"the tab these forms were written to is gone. "
            f"'doc push {rel}' rebuilds it from the local file.")
    if fetched["state"] == "conflict":
        raise ValueError(
            f"'{rel}' changed both locally and in the Doc since the last "
            f"sync — the resolve refuses to guess which wins. Compare "
            f"them by hand, then re-run 'morph resolve {rel}'.")
    warnings = list(fetched["marker_warnings"])
    path = Path(manuscript["path"]) / rel
    with contextlib.redirect_stdout(io.StringIO()):
        collect(db, manuscript, config, source="pre-morph-settle")
    # Judgment tags first (`_rule_judgments`), so record_resolution's
    # unmatched loop never sees them. Nothing is written until the local
    # file is known to merge — the same shape as `lens_resolve`.
    marked, rulings = _rule_judgments(fetched["marked"], written)
    replaces = [t for t in written if (t.get("proposed_old") or "") != ""]
    final, forms = passes.final_text_from_marked(
        marked, written=replaces, kinds=("replace",),
        local=path.read_text(encoding="utf-8"))
    final, _ = form_grammar.strip_form_remnants(
        final, [t["proposed_new"] for t in written])
    landed = _door_final_text(rel, fetched, final, path, "morph resolve")
    _apply_judgment_rulings(db, mid, rulings, _morph.MORPH_EVIDENCE)
    diffs = passes.record_resolution(db, mid, rel, forms,
                                     origin_type=_morph.MORPH_ORIGIN,
                                     evidence_type=_morph.MORPH_EVIDENCE,
                                     final_text=landed)
    gdocs._write_resolved_text(path, Path(manuscript["path"]), landed)
    with contextlib.redirect_stdout(io.StringIO()):
        collect(db, manuscript, config, source="morph-settle",
                episode=NO_EPISODE)
    still_marked = _clear_door_forms(db, manuscript, rel, written,
                                     fetched["marked"], docs_service,
                                     final, warnings)
    after = {t["id"]: dict(db.one(
        "SELECT * FROM doc_threads WHERE id = ?", (t["id"],)))
        for t in written}
    states = [t["state"] for t in after.values()]
    # The form IS the finding's verdict (author ruling 2026-09-06,
    # applied to morph the same way): a kept form accepts the finding,
    # an emptied one (or a deleted judgment tag) rejects it.
    verdicts = _lenses.propagate_verdicts(db, manuscript, after.values(),
                                          kind=_morph.MORPH_KIND)
    summary = {"rebuilt": False, "error": None, "usage": None}
    llms = sums.clients(config)
    if llms["essay"].enabled:
        try:
            sums.rebuild_one(db, manuscript, rel, llms)
            summary.update(rebuilt=True, usage=sums.stats_lines(llms))
        except Exception as err:                        # noqa: BLE001
            summary["error"] = str(err)
    candidate = passes.settle_learnings(db, manuscript, diffs, config)
    return {"file": rel, "accepted": states.count("cleaned"),
            "declined": states.count("declined"),
            "forms": len(forms), "diffs": diffs, "warnings": warnings,
            "summary": summary, "pattern_candidate": candidate,
            "findings": verdicts, "tab_still_marked": still_marked}


def lens_unmark(db: Database, manuscript: dict, file: str,
                force: bool = False, services=None) -> dict:
    """Take the lens forms back out of the tab: every written lens thread
    returns to its pre-push state and the tab is REBUILT from the local
    file. Like `filter unmark --force`, the rebuild is whole-tab: any
    rewording typed inside the forms, and any other edit made in the tab
    since the push, is lost — so it refuses without `force`, naming the
    exit that keeps such edits (`doc pull` first)."""
    from . import gdocs
    mid = manuscript["id"]
    rel = _resolve_relpath(manuscript, file)
    written = staging.door_threads(db, mid, rel, states=("written",),
                                   origin_type=LENS_ORIGIN)
    if not written:
        raise LookupError(f"no lens forms are out in {rel}'s tab.")
    if not force:
        raise ValueError(
            f"{len(written)} lens form(s) are out in {rel}'s tab, and taking "
            f"them back out REBUILDS THE WHOLE TAB from the local file: any "
            f"rewording typed inside them and any other edit made in the tab "
            f"since the push is lost. To keep an edit made OUTSIDE the "
            f"forms, 'doc pull {rel}' first. Then re-run with --force.")
    for t in written:
        db.update("doc_threads", t["id"], {"state": _pushed_from(t)})
    service, docs_service = _resolve_services(services, rel)
    gdocs.push_doc(db, manuscript, rel, service=service,
                   docs_service=docs_service)
    return {"file": rel, "reopened": len(written)}


def _fold_judgment(text: str, present: str, tag: str) -> str:
    """Remove the judgment's own paragraph (`present`: the braced form or
    the bare tag) and append the tag to the paragraph before it."""
    i = text.find(present)
    if i < 0:
        return text
    j = i
    while j > 0 and text[j - 1] in "\n ":
        j -= 1
    if j == 0:
        # Nothing before it to fold onto: keep the tag where it stands.
        return text[:i] + tag + text[i + len(present):]
    return text[:j] + tag + text[i + len(present):]


def _rule_judgments(marked: str, written: list[dict]
                    ) -> tuple[str, list[tuple[dict, bool]]]:
    """Judgment tags are INSERTION forms (`{{[Judgment: …]}}` as their
    own paragraph, nothing struck), ruled by presence, not matched by
    old text: the tag still in the tab, braced or unbraced, accepts the
    finding and folds back onto the END of the paragraph it follows
    (where the file has always carried an open judgment and where
    `lens repair` looks for it); the tag gone rejects it. Only the
    door's own insert threads are ruled, never an author's `{{…}}`.
    Pure: returns (marked text, [(thread, accepted)]) and writes
    nothing, so a resolve can still stop before any verdict lands."""
    rulings = []
    for t in [t for t in written if (t.get("proposed_old") or "") == ""]:
        tag = t["proposed_new"]
        braced = "{{" + tag + "}}"
        present = braced if braced in marked else (tag if tag in marked
                                                    else None)
        if present is not None:
            marked = _fold_judgment(marked, present, tag)
        rulings.append((t, present is not None))
    return marked, rulings


def _rule_lens_marked(marked: str, written: list[dict],
                      rulings: dict[str, str],
                      foreign: list[dict] = ()) -> str:
    """The Merge forms page's rulings on lens forms typed into the tab's
    text: a replacement's green half set to its ruling (`rule_forms_in_
    marked`); a judgment tag (an insertion, ruled by presence) kept on an
    acceptance and taken out, braces and all, on a decline."""
    by_id = {t["id"]: t for t in written}
    pairs = pair_external_forms(marked, written, foreign)
    tags = {tid: text for tid, text in rulings.items()
            if tid in by_id and not (by_id[tid].get("proposed_old") or "")}
    for tid, text in tags.items():
        form = pairs.get(tid)
        if form is None:
            raise ValueError(
                f"form {tid} is no longer in the tab, so its ruling cannot "
                f"be applied; nothing was landed")
        if not text.strip():
            marked = marked[:form["start"]] + marked[form["end"]:]
            pairs = pair_external_forms(marked, written, foreign)
    rest = {tid: text for tid, text in rulings.items() if tid not in tags}
    if rest:
        marked, _order = rule_forms_in_marked(marked, written, rest,
                                              foreign)
    return marked


def _apply_judgment_rulings(db: Database, mid: str, rulings,
                            evidence_type: str) -> None:
    for t, accepted in rulings:
        db.update("doc_threads", t["id"],
                  {"state": "cleaned" if accepted else "declined"})
        passes._edit_evidence(db, mid, t,
                              "resolved" if accepted else "declined",
                              evidence_type=evidence_type)


def _merge_local_edits(base: str, local: str, resolved: str) -> str | None:
    """Three-way, line by line: `base` is the tab's text as last agreed
    (its forms collapsed to the old half), `local` the file as it now
    stands, `resolved` the tab's text with the forms settled. Each
    side's changes against the base are kept; None when a local change
    touches lines the resolve also changed (it-459f2c04ef77)."""
    b, lo, r = (x.split("\n") for x in (base, local, resolved))

    def edits(other):
        return [(i1, i2, other[j1:j2]) for tag, i1, i2, j1, j2 in
                difflib.SequenceMatcher(None, b, other,
                                        autojunk=False).get_opcodes()
                if tag != "equal"]

    ours, theirs = edits(lo), edits(r)
    for a1, a2, ra in ours:
        for c1, c2, rc in theirs:
            if (a1, a2, ra) == (c1, c2, rc):
                continue
            if a1 <= c2 and c1 <= a2:
                return None
    merged = list(b)
    every = {(e[0], e[1], tuple(e[2])) for e in ours + theirs}
    for i1, i2, lines in sorted(every, key=lambda e: (e[0], e[1]),
                                reverse=True):
        merged[i1:i2] = list(lines)
    return "\n".join(merged)


def _door_final_text(rel: str, fetched: dict, final: str, path: Path,
                     verb: str) -> str:
    """The text a door's resolve writes: the resolved tab text, with any
    local edit made since the last push kept (it-459f2c04ef77). The
    resolve used to write the tab's text over the file and silently
    revert such an edit. An edit that meets a form's own lines cannot
    be kept beside it, and stops the resolve before anything settles."""
    from . import gdocs
    from .revisions import strip_embed_lines

    if fetched["state"] != "local_ahead":
        return final
    local = normalize_markdown(strip_embed_lines(
        path.read_text(encoding="utf-8")))
    merged = _merge_local_edits(fetched["collapsed"], local,
                                normalize_markdown(final))
    if merged is None:
        raise ValueError(
            f"'{rel}' was edited locally since the last push, on a line "
            f"that also carries one of the tab's forms, so the resolve "
            f"cannot keep both and has settled nothing. Make that edit in "
            f"the Doc tab instead (or undo it in {rel}), then re-run "
            f"'{verb} {rel}'.")
    return merged


def _clear_door_forms(db: Database, manuscript: dict, rel: str,
                      written: list[dict], marked: str, docs_service,
                      base_text: str, warnings: list[str]) -> bool:
    """Take a door's settled forms out of the tab IN PLACE — the markers
    and each form's losing half, nothing else — so no follow-up push is
    needed to clear them, and a comment anchored on any other text in
    the tab keeps its anchor. Never a rebuild: the author's constraint
    is that clearing the tab must not orphan a comment
    (it-459f2c04ef77). Returns True when some form is still there."""
    from . import gdocs

    rows = [dict(db.one("SELECT * FROM doc_threads WHERE id = ?",
                        (t["id"],))) for t in written]

    def where(r: dict) -> int:
        old = r.get("proposed_old") or ""
        at = marked.find(f"<<{old}>>" if old
                         else "{{" + (r.get("proposed_new") or "") + "}}")
        return at if at >= 0 else len(marked)

    outcomes = [{"old": r.get("proposed_old") or "",
                 "new": r.get("proposed_new") or "",
                 "keep": "new" if r["state"] == "cleaned" else "old"}
                for r in sorted(rows, key=where)
                if r["state"] in ("cleaned", "declined")]
    try:
        faults = gdocs.settle_forms_in_tab(
            db, manuscript, rel, outcomes, docs_service,
            base_text=base_text,
            remnants=[r.get("proposed_new") or "" for r in rows])
    except Exception as err:                            # noqa: BLE001
        faults = [str(err)]
    if faults:
        warnings.append(
            f"the resolve landed locally, but {rel}'s tab still shows some "
            f"of its forms (" + "; ".join(faults) + "). Nothing was "
            f"rebuilt; 'doc push {rel}' takes settled forms out in place.")
    return bool(faults)


def lens_resolve(db: Database, manuscript: dict, config: dict, file: str,
                services=None,
                rulings: dict[str, str] | None = None) -> dict:
    """Read the tab back and finalize the lens forms — `filter resolve`'s
    doc road for the lens door: the author's post-edits win, a
    hand-resolved form's verdict is inferred from the prose
    (it-4c5a8038c304), evidence lands as `lens_edit` under NO episode,
    a local edit made since the push is kept, and the settled forms are
    taken out of the tab in place (`_clear_door_forms`,
    it-459f2c04ef77).

    An emptied green half (`<<old>>{{}}`) is a decline, as on the filter
    road. `rulings` (thread id → text, '' to decline) are rulings made on
    the Merge forms page, applied to the tab's text as if typed there
    before it is read back; a judgment tag's ruling keeps the tag
    (accept) or takes it out of the tab (decline)."""
    from . import gdocs
    from . import summaries as sums
    mid = manuscript["id"]
    rel = _resolve_relpath(manuscript, file)
    written = staging.door_threads(db, mid, rel, states=("written",),
                                   origin_type=LENS_ORIGIN)
    if not written:
        raise LookupError(
            f"no lens forms are out in {rel} — 'lens push {rel}' writes "
            f"the staged lens edits into its tab.")
    # checkout=False for the reason filter_resolve's doc branch gives:
    # the push's own levelling write checked the file out BY DESIGN.
    _filter_capture(db, manuscript, rel, "lens resolve", checkout=False)
    service, docs_service = _resolve_services(services, rel)
    fetched = gdocs.tab_marked_markdown(db, manuscript, rel,
                                        service, docs_service)
    if fetched["state"] == "missing":
        raise LookupError(
            f"'{rel}' has no matching section in the master Doc export — "
            f"the tab these forms were written to is gone. "
            f"'doc push {rel}' rebuilds it from the local file.")
    if fetched["state"] == "conflict":
        raise ValueError(
            f"'{rel}' changed both locally and in the Doc since the last "
            f"sync — the resolve refuses to guess which wins. Compare "
            f"them by hand, then re-run 'lens resolve {rel}'.")
    warnings = list(fetched["marker_warnings"])
    path = Path(manuscript["path"]) / rel
    with contextlib.redirect_stdout(io.StringIO()):
        collect(db, manuscript, config, source="pre-lens-settle")
    # Judgment tags first (`_rule_judgments`), so record_resolution's
    # unmatched loop never sees them. Nothing is written until the local
    # file is known to merge.
    replaces = [t for t in written if (t.get("proposed_old") or "") != ""]

    def settle(marked: str):
        marked = restore_emptied_forms(marked, replaces)
        marked, judged = _rule_judgments(marked, written)
        final, forms = passes.final_text_from_marked(
            marked, written=replaces, kinds=("replace",),
            local=path.read_text(encoding="utf-8"))
        final, _ = form_grammar.strip_form_remnants(
            final, [t["proposed_new"] for t in written])
        return final, forms, judged

    tab_final = None
    foreign = foreign_records(db, mid, rel, written) if rulings else []
    if rulings:
        # The page's words land in the file; the in-place clear below
        # keeps the tab's own green halves, so the tab is then recorded
        # as reading THOSE (each kept ruling read as the tab holds it),
        # and the caller's push brings it up to the file.
        held = pair_external_forms(fetched["marked"], written, foreign)
        as_tab = {tid: (held[tid]["new"] if text.strip() and tid in held
                        else text) for tid, text in rulings.items()}
        tab_final = settle(_rule_lens_marked(fetched["marked"], written,
                                             as_tab, foreign))[0]
    final, forms, judged = settle(
        _rule_lens_marked(fetched["marked"], written, rulings, foreign)
        if rulings else fetched["marked"])
    landed = _door_final_text(rel, fetched, final, path, "lens resolve")
    _apply_judgment_rulings(db, mid, judged, LENS_EVIDENCE)
    diffs = passes.record_resolution(db, mid, rel, forms,
                                     origin_type=LENS_ORIGIN,
                                     evidence_type=LENS_EVIDENCE,
                                     final_text=landed)
    gdocs._write_resolved_text(path, Path(manuscript["path"]), landed)
    with contextlib.redirect_stdout(io.StringIO()):
        collect(db, manuscript, config, source="lens-settle",
                episode=NO_EPISODE)
    still_marked = _clear_door_forms(db, manuscript, rel, written,
                                     fetched["marked"], docs_service,
                                     tab_final if tab_final is not None
                                     else final, warnings)
    after = {t["id"]: dict(db.one(
        "SELECT * FROM doc_threads WHERE id = ?", (t["id"],)))
        for t in written}
    states = [t["state"] for t in after.values()]
    # The form IS the finding's verdict (author ruling 2026-09-06): a
    # kept form accepts the finding, an emptied one — a deleted judgment
    # tag — rejects it.
    from . import lenses as _lenses
    verdicts = _lenses.propagate_verdicts(db, manuscript, after.values())
    summary = {"rebuilt": False, "error": None, "usage": None}
    llms = sums.clients(config)
    if llms["essay"].enabled:
        try:
            sums.rebuild_one(db, manuscript, rel, llms)
            summary.update(rebuilt=True, usage=sums.stats_lines(llms))
        except Exception as err:                        # noqa: BLE001
            summary["error"] = str(err)
    candidate = passes.settle_learnings(db, manuscript, diffs, config)
    return {"file": rel, "accepted": states.count("cleaned"),
            "declined": states.count("declined"),
            "forms": len(forms), "diffs": diffs, "warnings": warnings,
            "summary": summary, "pattern_candidate": candidate,
            "findings": verdicts, "tab_still_marked": still_marked}


def filter_unmark(db: Database, manuscript: dict, file: str,
                  force: bool = False, services=None) -> dict:
    """Put the original text back and RETURN the written forms to
    `accepted`. Two lines of recovery for a state that is fully
    described by the bytes — including the crash between "compose" and
    "write threads", which leaves a marked file with no written rows.

    Returned to `accepted`, not withdrawn, and the difference matters:
    the author's verdicts survive. Unmark undoes the MARKING, not the
    triage. `filter resolve` applies them, `filter triage --undo` reopens
    them, `filter abandon` throws them away — and the author chooses
    which, because discarding a verdict is never something a recovery
    verb does on its own.

    In DOC mode there are no local bytes to strip, so the recovery is
    `critique rollback`'s own trick (§2.5): return the `written` threads
    to `accepted` FIRST — which is what lifts `push_doc`'s
    `forms_pending` refusal — then `push_doc` the unchanged local file to
    rebuild the tab clean. The verdicts survive as on the local road.

    **The rebuild is WHOLE-TAB, and the refusal must say so.** It is not
    only the green halves that go: `push_doc` reconstructs the essay's
    tab from the local file, so an edit the author made anywhere else in
    that tab since the push is destroyed too, and nothing has recorded
    it. That is why this branch alone requires `--force` (Q-4) — the one
    place doc mode is deliberately less convenient than local, because
    it is the one place the loss is unrecoverable.

    The refusal names the exit that costs nothing: `doc pull <essay>`
    brings a Doc-side edit made OUTSIDE the marked passages down to the
    local file first, leaving the tab and the forms alone (§2.6), after
    which this verb costs only the green halves. Preserving that edit
    HERE was considered and refused: it would put a tab read and a
    three-way inside a recovery verb, which is new machinery in the one
    place the author reaches for when something has already gone wrong."""
    from . import gdocs

    mid = manuscript["id"]
    rel = _resolve_relpath(manuscript, file)
    written = staging.door_threads(db, mid, rel, states=("written",),
                                   origin_type=FILTER_ORIGIN)
    path = Path(manuscript["path"]) / rel
    if _file_run_mode(db, mid, rel) == "doc":
        if not force:
            raise ValueError(
                f"{len(written)} form(s) of {rel} are out in the Google "
                f"Doc, and taking them back out REBUILDS THE WHOLE TAB "
                f"from the local file. Everything you have typed in that "
                f"tab since the push goes: the rewording inside the "
                f"green halves, and any other edit you made anywhere "
                f"else in {rel}'s tab. None of it is recorded anywhere "
                f"else. (The file on disk is untouched either way — it "
                f"has held the old essay throughout.) "
                f"To keep your wording, finish in the Doc and 'filter "
                f"resolve {rel}'. To keep an edit you made OUTSIDE the "
                f"marked passages, run 'doc pull {rel}' first: it brings "
                f"that edit down to the file and leaves the tab and the "
                f"forms alone. Then re-run with --force.")
        # Withdraw FIRST: `push_doc`'s DB guard refuses while any form is
        # `written`, and it is right to. Returning the threads to their
        # PRE-PUSH state is what lifts it.
        for t in written:
            db.update("doc_threads", t["id"], {"state": _pushed_from(t)})
        service, docs_service = _resolve_services(services, rel)
        gdocs.push_doc(db, manuscript, rel, service=service,
                       docs_service=docs_service)
        return {"file": rel, "reopened": len(written), "mode": "doc",
                "text": path.read_text(encoding="utf-8"),
                "marker_warnings": []}
    _checkout_gate(db, manuscript, rel)
    text, marker_warnings = staging.unmark(path)
    for t in written:
        db.update("doc_threads", t["id"], {"state": _pushed_from(t)})
    return {"file": rel, "reopened": len(written), "mode": "local",
            "text": text, "marker_warnings": marker_warnings}


def filter_rollback(db: Database, manuscript: dict, config: dict, file: str,
                    name: str | None = None) -> dict:
    """Restore the run's pinned source version. The verdicts STAY: they
    are evidence, and evidence is not undone by putting text back."""
    mid = manuscript["id"]
    rel = _resolve_relpath(manuscript, file)
    row = db.one(
        "SELECT * FROM filter_runs WHERE manuscript_id = ? AND file = ? "
        + ("AND filter = ? " if name else "")
        + "ORDER BY created_at DESC LIMIT 1",
        (mid, rel, name) if name else (mid, rel))
    if row is None:
        raise LookupError(f"no filter run on {rel} to roll back.")
    run = dict(row)
    # The DB guard, FIRST and in either mode (§2.5 / D-4). In doc mode
    # the local file is unmarked, so the byte check below is BLIND: the
    # rollback would proceed, restoring the pin over a file whose forms
    # are sitting in the Doc pointed at text that no longer exists there,
    # with the author's rewordings destroyed and nothing left to recover
    # them from. That is exactly the failure the byte refusal exists to
    # prevent, so it gets a refusal that can see it. Ordered
    # most-informative first, the shape `push_doc`'s two guards use, and
    # both stay separately reachable.
    out = [t for t in _run_threads(db, mid, run)
           if t["state"] == "written"]
    if out:
        mode = _run_mode(run)
        where = ("in the Google Doc" if mode == "doc"
                 else "in the file on disk")
        unmark = (f"filter unmark {rel} --force" if mode == "doc"
                  else f"filter unmark {rel}")
        raise ValueError(
            f"{len(out)} form(s) of this run are still out {where}, and "
            f"you may have already reworded them — a rollback would "
            f"destroy those edits with nothing left to recover them "
            f"from. Finalize what is there ('filter resolve {rel}'), or "
            f"take the forms back out ('{unmark}'), and then roll back "
            f"if you still want to.")
    _checkout_gate(db, manuscript, rel)
    # A marked file is mid-settle: its bytes are staged proposals the
    # author may have post-edited, and rolling back over them would
    # discard those edits AND leave written threads pointing at text
    # that is no longer there. Refuse, naming both exits — the same
    # shape `filter abandon` uses, and for the same reason: the author
    # decides whether the pause ends in an apply or an undo.
    #
    # Chosen over documenting an orphan recovery because the orphan this
    # would create is worse than the one `filter status` already finds:
    # there the bytes describe the state completely, whereas a rollback
    # mid-pause destroys the author's post-edits with nothing left to
    # recover them from.
    if staging.is_marked((Path(manuscript["path"]) / rel)
                         .read_text(encoding="utf-8")):
        raise ValueError(
            f"{rel} is mid-settle: its bytes carry staged forms you may "
            f"have already reworded, and a rollback would destroy those "
            f"edits with nothing left to recover them from. Finalize "
            f"('filter resolve {rel}') or put the original text back "
            f"('filter unmark {rel}') first — then roll back if you "
            f"still want to.")
    with contextlib.redirect_stdout(io.StringIO()):
        collect(db, manuscript, config, source="pre-filter-rollback")
    text = staging.rollback(db, manuscript, rel, run["source_version_id"])
    with contextlib.redirect_stdout(io.StringIO()):
        collect(db, manuscript, config, source="filter-rollback",
                episode=NO_EPISODE)
    return {"file": rel, "run": run, "restored_chars": len(text)}


def filter_abandon(db: Database, manuscript: dict, file: str,
                   name: str | None = None) -> dict:
    """Drop an active run and withdraw its open proposals. Written forms
    are NOT touched — the file's bytes carry them, and `filter unmark`
    is the verb that ends that state."""
    mid = manuscript["id"]
    rel = _resolve_relpath(manuscript, file)
    run = _filter_run_row(db, manuscript, rel, name)
    threads = _run_threads(db, mid, run)
    written = [t for t in threads if t["state"] == "written"]
    if written:
        raise ValueError(
            f"{rel} is marked — {len(written)} form(s) are written into "
            f"the file. Finalize ('filter resolve {rel}') or put the text "
            f"back ('filter unmark {rel}') before abandoning the run.")
    withdrawn = 0
    for t in threads:
        if t["state"] in ("proposed", "accepted", "rejected"):
            db.update("doc_threads", t["id"], {"state": "withdrawn"})
            withdrawn += 1
    db.update("filter_runs", run["id"], {"status": "abandoned"})
    return {"file": rel, "run": dict(run, status="abandoned"),
            "withdrawn": withdrawn}


def filter_status(db: Database, manuscript: dict,
                  file: str | None = None) -> dict:
    """Run history per (filter, file) with the tallies, so a filter that
    never settles down is visible without the author having to notice
    it — plus the orphaned-mark detection: bytes that carry forms with
    no matching written row.

    A doc-mode run with forms out carries its TAB URL, read from the
    stored mapping — no network, no credentials. The status verb is
    where an author goes to find a run they have half-forgotten, and on
    the Doc road the forms are somewhere this shell cannot show them.

    The orphan scan is BYTE-based and therefore covers LOCAL mode only.
    That is the one doctrine cost doc mode pays (RISK-1): forms left in
    a tab with no rows describing them cannot be detected from here
    without a network call this verb has no credentials for. The report
    says so rather than letting a clean scan read as a clean bill of
    health, and names the documented recovery."""
    from . import filters as flt
    from . import gdocs

    mid = manuscript["id"]
    where = "WHERE manuscript_id = ?" + (" AND file = ?" if file else "")
    args = (mid, file) if file else (mid,)
    rows = [dict(r) for r in db.all(
        f"SELECT * FROM filter_runs {where} ORDER BY created_at", args)]
    classes = {f["name"]: f["class"] for f in flt.list_filters(manuscript)}
    links = gdocs._mapping(db, manuscript).get("gdocs", {})
    master_id = links.get("_master_id")
    # One read of every filter-origin thread, grouped by run, instead of
    # one `_run_threads` query per run: the report would otherwise cost
    # a full scan of the filter threads for each run in the history.
    # origin_id is '{run_id}:{file}:{ordinal}', so dropping the last
    # segment gives the run's key; rows keep the global (created_at, id)
    # order, which is the order the per-run query returned.
    by_key: dict[str, list[dict]] = {}
    for r in db.all(
            "SELECT * FROM doc_threads WHERE manuscript_id = ? AND "
            "origin_type = ?" + (" AND file = ?" if file else "")
            + " ORDER BY created_at, id",
            (mid, FILTER_ORIGIN, file) if file else (mid, FILTER_ORIGIN)):
        t = dict(r)
        by_key.setdefault((t["origin_id"] or "").rsplit(":", 1)[0],
                          []).append(t)
    runs = []
    for run in rows:
        threads = [t for t in by_key.get(f"{run['id']}:{run['file']}", [])
                   if t["file"] == run["file"]]
        drift = (classes.get(run["filter"])
                 if classes.get(run["filter"]) not in (None, run["class"])
                 else None)
        mode = _run_mode(run)
        forms_out = sum(1 for t in threads if t["state"] == "written")
        tab_id = (links.get(run["file"]) or {}).get("tab_id")
        runs.append({
            "id": run["id"], "filter": run["filter"], "file": run["file"],
            "class": run["class"], "class_now": drift,
            "mode": mode, "forms_out": forms_out,
            "tab_url": (gdocs.tab_url(master_id, tab_id)
                        if mode == "doc" and forms_out
                        and master_id and tab_id else None),
            "status": run["status"], "cursor": run["cursor"],
            "unit_count": run["unit_count"],
            "date": (run["created_at"] or "")[:10],
            "has_registry": bool((run["registry"] or "").strip()),
            "state_chars": len(run["state"] or ""),
            **_run_tallies(threads)})
    orphans = []
    root = Path(manuscript["path"])
    for rel in sorted({r["file"] for r in rows} if rows else set()):
        path = root / rel
        if not path.exists():
            continue
        if not staging.is_marked(path.read_text(encoding="utf-8")):
            continue
        if not staging.door_threads(db, mid, rel, states=("written",),
                                    origin_type=FILTER_ORIGIN):
            orphans.append(rel)
    doc_files = sorted({r["file"] for r in runs if r["mode"] == "doc"})
    return {"runs": runs, "orphaned_marks": orphans,
            "orphan_scan_note": (
                f"The orphan scan above reads the BYTES on disk, so it "
                f"covers the LOCAL road only. "
                f"{', '.join(doc_files)} has had forms in the Doc, and a "
                f"tab left carrying forms that no row describes cannot "
                f"be seen from here — that would take a network call "
                f"this verb has no credentials for. If a tab still shows "
                f"struck-and-green text for a finished essay, 'doc push "
                f"<essay>' rebuilds it from the local file."
                if doc_files else None)}


# ====================================================================
# Outside callers (docs/outside-caller-design.md).
#
# A tool that is not one of AuthorLM's own passes — ytlm keeping a
# corpus document as a manuscript is the first — proposes text the same
# way a pass does: as <<old>>{{new}} forms in the tab, ruled on there by
# the author, landed by an explicit resolve. It has no run row, no
# finding, no margin comment to start from; it has a list of revisions
# and its own name. These two verbs are that door: `stage_revisions`
# puts the forms out, `resolve_revisions` reads one tab back. The read
# they are planned from is `gdocs.read_manuscript`.
#
# Every outside caller's threads carry ONE `origin_type`, so no caller
# can ever collide with a pass's rows; the caller's own name rides in
# the thread metadata and is what `resolve_revisions` selects on.
# ====================================================================

EXTERNAL_ORIGIN = "external"
EXTERNAL_EVIDENCE = "external_edit"


def _external_threads(db: Database, manuscript_id: str, file: str,
                      origin: str, states=("written",)) -> list[dict]:
    """One outside caller's threads on one file, in staging order."""
    return [t for t in passes.staged_threads(
                db, manuscript_id, file, states=states,
                origin_type=EXTERNAL_ORIGIN)
            if (loads(t.get("metadata"), {}) or {}).get("origin") == origin]


def stage_revisions(db: Database, manuscript: dict, file: str,
                    revisions: list[dict], origin: str,
                    service, docs_service,
                    config: dict | None = None) -> dict:
    """Put an outside caller's revisions into `file`'s tab as pending
    forms: replacements as `<<old>>{{new}}`, additions as `{{new}}`.
    The local file is not changed; nothing lands until
    `resolve_revisions`.

    Each revision is `{old, new, note, after, anchor_paragraph}`:

    - `old` non-empty: a REPLACEMENT of that exact text, which must sit
      inside one paragraph of the file. `anchor_paragraph` (1-based,
      into the file's blank-line-separated paragraphs, headings
      included) names the paragraph; omitted, the text must occur in
      exactly one.
    - `old == ""`: an ADDITION, a paragraph of its own after the
      paragraph that contains `after` (some of its words, found in
      exactly one paragraph; `anchor_paragraph` picks one when they are
      in several). `anchor_paragraph` alone still works, as the number
      of the paragraph it follows. Either way the record keeps the
      paragraph's WORDS (`anchor_text`) and the heading above it
      (`anchor_heading`), never only a number, so the form can be found
      again and checked (`gdocs.reconcile_forms`). Additions at one
      anchor read in the tab in the order given. Paragraph 0 is the
      start of the tab and is taken only for a file with no paragraphs
      yet: the shared writer puts a head insertion on the first
      paragraph's own line, so on a file that has text the addition goes
      after paragraph 1 or later.
    - `new` is one paragraph on one line, free of the reserved markers.
    - `cut: true` with `old` and no `new`: a CUT. It shows as the old
      text struck beside `form_grammar.CUT_MARK`; accepting it takes the
      old text out, with its line when nothing else is left on it.
    - `note` is the one-line why, kept on the thread.

    `origin` is the caller's name ("ytlm"). The threads are
    `origin_type='external'` rows with the name in their metadata.

    What is held, and how it is said. A revision that cannot be staged
    is returned in `failed` with its reason and the rest go ahead.

    A tab that already has forms out (any producer's) takes new ones
    beside them, marked in place (`gdocs.in_place_view`): no levelling
    push, which would wipe the open forms, and no pull, which would
    bring their markers home. A revision is declined only when it
    collides (`gdocs.form_collision`): a replacement whose old text
    overlaps an open form, or an addition whose paragraph holds one, or
    either on a paragraph edited locally since the tab was written.
    When the tab was edited outside its forms, nothing can go in beside
    them (that edit must come home through the forms' resolve first):
    every revision comes back in `failed`, naming the resolve verbs.
    The same for a file that is mid-rewrite or marked. Only an unknown
    file raises.

    A file with no tab yet (new, from `docs.add_doc`) gets its tab from
    the writer's own levelling push, so a new tab can arrive as a
    heading plus additions. A file left checked out by an earlier push
    is pulled first (the standing protocol, `lens_push`'s), so an edit
    the author made in the tab is brought home, and observed, before
    the old halves are read from the file.

    Returns {"file", "origin", "written": [{"id", "index", "old", "new",
    "note", "anchor_paragraph", "anchor_text"}], "failed": [(revision,
    reason)], "url", "warnings", "in_place"} — `index` is the revision's
    place in the list handed in, `failed` carries the caller's own
    dicts, `in_place` says the forms went in beside open ones."""
    from . import gdocs
    from .revisions import _paragraphs

    origin = (origin or "").strip()
    if not origin:
        raise ValueError("an outside caller names itself: origin is empty")
    mid = manuscript["id"]
    rel = _resolve_relpath(manuscript, file)
    path = Path(manuscript["path"]) / rel
    revisions = list(revisions or [])
    result: dict = {"file": rel, "origin": origin, "written": [],
                    "failed": [], "url": None, "warnings": [],
                    "in_place": False}

    def tab_link() -> str | None:
        links = gdocs.doc_status(db, manuscript)
        entry = links.get(rel)
        if links.get("_master_id") and isinstance(entry, dict) \
                and entry.get("tab_id"):
            return gdocs.tab_url(links["_master_id"], entry["tab_id"])
        return None

    def held(reason: str) -> dict:
        result["failed"] = [(r, reason) for r in revisions]
        result["url"] = tab_link()
        return result

    if not revisions:
        result["url"] = tab_link()
        return result
    owner_only = structure.owner_edits_reason(
        (Path(manuscript["path"]) / structure.TOC_FILENAME).read_text(
            encoding="utf-8")
        if (Path(manuscript["path"]) / structure.TOC_FILENAME).exists()
        else "", rel)
    if owner_only:
        return held(owner_only)
    pending = gdocs.forms_pending(db, mid, rel)
    # A tab with forms out is neither pulled (the pull would bring the
    # forms' markers into the file) nor levelled by a push (it would
    # wipe them): the new forms are marked beside them, below.
    pulled = None
    if not pending:
        try:
            pulled = gdocs.level_from_doc(db, manuscript, rel, service,
                                          docs_service)
        except LookupError as err:
            return held(str(err))
    if pulled is not None:
        if rel in pulled.get("changed", []):
            with contextlib.redirect_stdout(io.StringIO()):
                collect(db, manuscript, config or {},
                        source="pre-external-stage")
            result["warnings"].append(
                f"{rel} was edited in the Doc since the last push; that "
                f"edit was pulled into the local file before staging.")
    text = path.read_text(encoding="utf-8")
    if is_placeholder(text):
        return held(f"{rel} is mid-rewrite: an active writeup holds it")
    if staging.is_marked(text):
        return held(f"{rel} carries pending forms on disk (mid-settle)")
    paragraphs = _paragraphs(text)
    # A comic strip: the paragraphs a revision names are its live lines'
    # words (`passes.strip_lines`), one form per line, no additions.
    lines = passes.strip_lines(manuscript["path"], rel, text)
    strip = passes.strip_hidden(manuscript["path"], rel, text) is not None
    if strip:
        if pending:
            return held(f"{rel} is a comic strip whose tab already has forms "
                        f"out; merge them before staging more")
        paragraphs = [line["words"] for line in lines]
    view = None
    if pending:
        try:
            view = gdocs.in_place_view(db, manuscript, rel, text, service,
                                       docs_service)
        except LookupError as err:
            return held(f"{err} — {_resolve_verbs(db, mid, rel)}")

    rows: list[tuple[int, dict, dict]] = []      # (index, revision, thread)
    claimed: dict[int, list[str]] = {}
    for index, rev in enumerate(revisions):
        if not isinstance(rev, dict):
            result["failed"].append((rev, "a revision is a dict of old, "
                                          "new, note, anchor_paragraph"))
            continue
        old = rev.get("old") or ""
        new = (rev.get("new") or "").strip("\n")
        anchor = rev.get("anchor_paragraph")
        after = rev.get("after")
        why = None
        cut = rev.get("cut") is True
        if form_grammar.CUT_MARK in old + new + (text if cut else ""):
            why = (f"the file or the revision holds the words "
                   f"'{form_grammar.CUT_MARK}', which mark a cut")
        elif cut and (new or not old.strip() or strip):
            why = ("a cut names the old text and gives no new text"
                   if not strip else "a comic strip takes no cut: a form may "
                   "change only the words of a line")
        elif cut:
            new = form_grammar.CUT_MARK
        try:
            form_grammar.assert_no_pending_markers(old, new)
        except ValueError as err:
            why = why or str(err)
        if why is None and not new.strip():
            why = ("new text is empty — to propose taking the old text "
                   "out, give \"cut\": true")
        if why is None and "\n" in new:
            why = ("new text spans lines — one paragraph, on one line, "
                   "per revision")
        if why is None and anchor is not None and (
                isinstance(anchor, bool) or not isinstance(anchor, int)):
            why = "anchor_paragraph is a whole number"
        if why is None and after is not None and not (
                isinstance(after, str) and after.strip()):
            why = "after is some words of the paragraph an addition follows"
        if why is None and after is not None and old:
            why = ("after is for an addition; a replacement is found by "
                   "its old text")
        if why is None and strip and not old:
            why = ("a comic strip takes no addition: a form may change only "
                   "the words of a line (add a line in the strip editor)")
        if why is None and strip:
            from . import comic
            if comic.has_tag(new):
                why = ("a balloon holds only words: the new text carries a "
                       "tag ([Footnote: …] and the like)")
        if why is None and old == "" and after is not None:
            hits = [n for n, p in enumerate(paragraphs, 1) if after in p]
            if anchor is not None and len(hits) > 1:
                hits = [n for n in hits if n == anchor] or hits
            if not hits:
                why = "after text not found in any paragraph of the file"
            elif len(hits) > 1:
                why = (f"after text occurs in paragraphs "
                       f"{', '.join(map(str, hits))} — quote more of the "
                       f"paragraph, or name one with anchor_paragraph")
            else:
                anchor = hits[0]
        elif why is None and old == "":
            if anchor is None:
                why = "an addition names the paragraph it follows (after)"
            elif not 0 <= anchor <= len(paragraphs):
                why = (f"anchor paragraph {anchor} out of range — the "
                       f"file has {len(paragraphs)}")
            elif anchor == 0 and paragraphs:
                why = ("anchor_paragraph 0 is for a file with no "
                       "paragraphs yet — on this file, add after "
                       "paragraph 1 or later")
        elif why is None:
            if anchor is None:
                hits = [n for n, p in enumerate(paragraphs, 1) if old in p]
                if len(hits) == 1:
                    anchor = hits[0]
                elif not hits:
                    why = ("old text not found verbatim inside one "
                           "paragraph of the file")
                else:
                    why = (f"old text occurs in paragraphs "
                           f"{', '.join(map(str, hits))} — name one with "
                           f"anchor_paragraph")
            elif not 1 <= anchor <= len(paragraphs):
                why = (f"anchor paragraph {anchor} out of range — the "
                       f"file has {len(paragraphs)}")
            elif old not in paragraphs[anchor - 1]:
                why = f"old text is not in paragraph {anchor} verbatim"
            if why is None and strip and paragraphs[anchor - 1].count(old) > 1:
                why = (f"old text occurs more than once in line {anchor} of "
                       f"the strip — quote more of it")
            if why is None and strip and claimed.get(anchor):
                why = (f"line {anchor} of the strip already has a revision in "
                       f"this batch; a strip line takes one form at most")
            if why is None and any(old in o or o in old
                                   for o in claimed.get(anchor, [])):
                why = (f"overlaps another revision of paragraph {anchor} "
                       f"in this batch")
        anchor_text = None
        if why is None and old == "":
            at, anchor_text = gdocs._insertion_anchor(paragraphs, anchor)
            heading = gdocs.heading_above(paragraphs, at)
        elif why is None:
            at, heading = anchor, gdocs.heading_above(paragraphs, anchor)
        if why is None and view is not None:
            why = gdocs.form_collision(view, "replace" if old else "insert",
                                       at, old)
        if why is not None:
            result["failed"].append((rev, why))
            continue
        if old:
            claimed.setdefault(anchor, []).append(old)
        row = ko_fields("dt")
        meta = loads(row.get("metadata"), {}) or {}
        meta.update(kind="replace" if old else "insert",
                    anchor_paragraph=anchor, anchor_heading=heading,
                    original_new=new, origin=origin, index=index)
        if cut:
            meta["cut"] = True
        if strip:
            from . import comic
            meta["strip"] = comic.line_identity(
                lines[anchor - 1], at=paragraphs[anchor - 1].index(old))
        if not old:
            meta["anchor_text"] = anchor_text
        row.update(
            manuscript_id=mid, origin_type=EXTERNAL_ORIGIN,
            origin_id=f"{origin}:{rel}:{row['id']}", file=rel,
            anchor_quote=None, proposed_old=old, proposed_new=new,
            note=rev.get("note") or "", state="proposed",
            our_reply_ids="[]", last_author_reply_id=None,
            scope_kind="file", scope_ref=rel, metadata=json.dumps(meta))
        db.insert("doc_threads", row)
        rows.append((index, rev, row))
    if not rows:
        result["url"] = tab_link()
        return result

    # The writer lands each insertion at the END of its anchor paragraph,
    # so at one anchor the LAST written sits first: hand the insertions
    # over in reverse and the tab reads them in the caller's order
    # (`directives._stage_doc` does the same for its definitions).
    threads = ([t for _, _, t in rows if t["proposed_old"]]
               + [t for _, _, t in reversed(rows) if not t["proposed_old"]])
    try:
        wrote = gdocs.write_pending_forms(db, manuscript, rel, threads,
                                          service, docs_service,
                                          in_place=view)
    except Exception as err:
        for _, _, t in rows:
            db.update("doc_threads", t["id"], {"state": "withdrawn"})
        if not isinstance(err, (LookupError, ValueError)):
            raise
        result["failed"] += [(rev, str(err)) for _, rev, _ in rows]
        result["url"] = tab_link()
        return result
    written_ids = {t["id"] for t in wrote["written"]}
    reasons = {t["id"]: why for t, why in wrote["failed"]}
    for index, rev, t in rows:
        if t["id"] in written_ids:
            db.update("doc_threads", t["id"], {"state": "written"})
            meta = loads(t["metadata"], {})
            result["written"].append({
                "id": t["id"], "index": index, "old": t["proposed_old"],
                "new": t["proposed_new"], "note": t["note"],
                "anchor_paragraph": meta["anchor_paragraph"],
                "anchor_text": meta.get("anchor_text")})
        else:
            db.update("doc_threads", t["id"], {"state": "withdrawn"})
            result["failed"].append(
                (rev, reasons.get(t["id"], "not written")))
    if len(written_ids) < len(rows):
        _pair_failed_forms(db, manuscript, rel,
                           [t for _, _, t in rows
                            if t["id"] not in written_ids],
                           service, docs_service, result)
    result["url"] = wrote["url"]
    result["in_place"] = view is not None
    result["warnings"] += _held_warnings(rel, wrote.get("level") or {})
    return result


def _resolve_verbs(db: Database, manuscript_id: str, rel: str) -> str:
    """The verbs that resolve `rel`'s open forms, one per producer, said
    for a held stage."""
    from . import gdocs

    verbs = []
    for r in db.all(
            "SELECT origin_type, metadata FROM doc_threads WHERE "
            "manuscript_id = ? AND file = ? AND state = 'written' "
            "ORDER BY created_at, id", (manuscript_id, rel)):
        if r["origin_type"] == EXTERNAL_ORIGIN:
            name = (loads(r["metadata"], {}) or {}).get("origin") or "?"
            verb = f"revise resolve {rel} --origin {name}"
        else:
            verb = gdocs._SETTLE_REMEDY.get(
                r["origin_type"], f"the {r['origin_type']} resolve "
                                  "for {file}").format(file=rel)
        if verb not in verbs:
            verbs.append(verb)
    return "open forms: " + "; ".join(f"'{v}'" for v in verbs)


def reconcile_revisions(db: Database, manuscript: dict, file: str,
                        service, docs_service,
                        origin: str | None = None) -> dict:
    """`gdocs.reconcile_forms` for one file: its tab read back, set
    against its records and the local file. Changes nothing."""
    from . import gdocs

    rel = _resolve_relpath(manuscript, file)
    marked = gdocs.tab_marked_markdown(db, manuscript, rel, service,
                                       docs_service).get("marked") or ""
    path = Path(manuscript["path"]) / rel
    local = path.read_text(encoding="utf-8") if path.exists() else ""
    return gdocs.reconcile_forms(db, manuscript, rel, marked, local,
                                 origin=(origin or "").strip() or None)


def _pair_failed_forms(db: Database, manuscript: dict, rel: str,
                       failed: list[dict], service, docs_service,
                       result: dict) -> None:
    """A form and its record are written together or not at all
    (nagarkar/authorllm#639). A revision that failed AFTER its form
    reached the tab (an insertion the export proof could not read back
    is left there) has had its record closed: take that form out in
    place, keeping the old text, and if it still stands, open its record
    again as `written` and say so, so the tab never holds a form with no
    record."""
    from . import gdocs

    def lone() -> list[tuple[dict, dict]]:
        marked = gdocs.tab_marked_markdown(db, manuscript, rel, service,
                                           docs_service).get("marked") or ""
        forms = gdocs.unpaired_forms(db, manuscript, rel, marked)["forms"]
        out = []
        for t in failed:
            old = t["proposed_old"] or ""
            f = next((f for f in forms if f["old"] == old and (
                old or f["new"] == t["proposed_new"])), None)
            if f is not None:
                forms.remove(f)
                out.append((t, f))
        return out

    stray = lone()
    if not stray:
        return
    gdocs.settle_forms_in_tab(
        db, manuscript, rel,
        [{"old": f["old"], "new": f["new"], "keep": "old"}
         for _, f in sorted(stray, key=lambda p: p[1]["start"])],
        docs_service, record_base=False)
    for t, _ in lone():
        db.update("doc_threads", t["id"], {"state": "written"})
        result["warnings"].append(
            f"{rel}: a form that failed its check could not be taken back "
            f"out of the tab, so its record stays open with it: "
            f"«{(t['proposed_new'] or '')[:70]}»")


def _held_warnings(rel: str, pushed: dict) -> list[str]:
    """A push's held paragraphs, said: a push inside a verb used to drop
    them, so a held local edit went unreported (2026-10-30)."""
    return [f"{rel}: a paragraph was held back from the tab because an "
            f"open comment is anchored in it; the local edit stays in the "
            f"file and pushes once the comment is addressed: "
            f"«{h['paragraph'][:70]}»" for h in (pushed.get("held") or [])]


def _pair_insert_forms(forms: list[dict], inserts: list[dict]
                       ) -> dict[str, dict]:
    """thread id → its own-line insertion form among `forms`: the same new
    text first, then the closest rewording (ratio 0.5 or better). An
    emptied form pairs with nothing."""
    from . import lint

    def flat(s: str) -> str:
        return " ".join(s.split())

    free = [f for f in forms if f["kind"] == "insert" and f["new"].strip()]
    pairs: dict[str, dict] = {}
    for t in inserts:                       # the same text, first
        hit = next((f for f in free if f["new"] == t["proposed_new"]), None)
        if hit is not None:
            free.remove(hit)
            pairs[t["id"]] = hit
    for t in inserts:                       # then the closest rewording
        if t["id"] in pairs or not free:
            continue
        k, _ = lint.closest_by_ratio(t["proposed_new"],
                                     [f["new"] for f in free], flat,
                                     floor=0.5)
        if k is not None:
            pairs[t["id"]] = free.pop(k)
    return pairs


def foreign_records(db: Database, manuscript_id: str, rel: str,
                    threads: list[dict]) -> list[dict]:
    """The open form records on `rel` that are not among `threads`:
    other producers' forms in the same tab, which a pairing of `threads`
    must leave alone (`gdocs.foreign_form_starts`)."""
    from . import gdocs

    own = {t["id"] for t in threads}
    return [dict(r) for r in db.all(
        "SELECT id, origin_type, proposed_old, proposed_new, metadata, state "
        "FROM doc_threads WHERE manuscript_id = ? AND file = ? AND state IN "
        f"({','.join('?' * len(gdocs.FORM_RECORD_STATES))}) "
        "ORDER BY created_at, id",
        (manuscript_id, rel, *gdocs.FORM_RECORD_STATES))
        if r["id"] not in own]


def pair_external_forms(marked: str, threads: list[dict],
                        foreign: list[dict] = ()) -> dict[str, dict]:
    """thread id → the form in `marked` (a tab's text with its forms
    intact) that the thread staged, as `form_grammar.pending_forms` gives
    it ({kind, old, new, start, end}). A replacement is its first
    unclaimed `<<old>>{{…}}` with the thread's old half; an addition is
    paired as `revise resolve` pairs it. A thread whose form is not in
    the tab (taken out by hand, or an addition emptied) is absent.
    Threads are taken in the order given (staging order). Forms that
    belong to `foreign` records (another producer's, `foreign_records`)
    are never paired to `threads`."""
    from .gdocs import foreign_form_starts, rendered_text

    theirs = foreign_form_starts(marked, threads, list(foreign))
    forms = [f for f in form_grammar.pending_forms(marked)
             if f["start"] not in theirs]
    pairs: dict[str, dict] = {}
    taken: set[int] = set()
    # The exact old half first; then the same text as the Doc renders it,
    # since the export can wrap a struck old half in its own emphasis
    # (`<<*He mistaketh …*>>` for a staged `He mistaketh …`, SMSTTD
    # nietzsche.md, 2026-11-10).
    for same in (lambda a, b: a == b,
                 lambda a, b: rendered_text(a) == rendered_text(b)):
        for t in threads:
            if not t.get("proposed_old") or t["id"] in pairs:
                continue
            hit = next((f for f in forms if f["kind"] == "replace"
                        and f["start"] not in taken
                        and same(f["old"], t["proposed_old"])), None)
            if hit is not None:
                taken.add(hit["start"])
                pairs[t["id"]] = hit
    pairs.update(_pair_insert_forms(
        forms, [t for t in threads if not t.get("proposed_old")]))
    return pairs


def rule_forms_in_marked(marked: str, threads: list[dict],
                         rulings: dict[str, str],
                         foreign: list[dict] = ()
                         ) -> tuple[str, dict[str, int]]:
    """`marked` with each ruled form's green half set to its ruling, as
    the author would type it in the tab: the text to land (an edit, or
    the form's own text for an acceptance), or '' to decline it. A ruling
    for a thread whose form is not in `marked` raises ValueError, so
    nothing lands on a ruling that could not be applied.

    Also returns, for each ruled addition that is not declined, its place
    among the tab's own-line additions (0-based, document order): its
    pairing is known, so a heavy rewording is not mistaken for a new
    paragraph and declined (`_rule_external_marked`). The place is
    counted among the additions not owned by `foreign` records."""
    from .gdocs import foreign_form_starts

    pairs = pair_external_forms(marked, threads, foreign)
    theirs = foreign_form_starts(marked, threads, list(foreign))
    inserts = [f["start"] for f in form_grammar.pending_forms(marked)
               if f["kind"] == "insert" and f["start"] not in theirs]
    order = {tid: inserts.index(pairs[tid]["start"]) for tid, text
             in rulings.items() if tid in pairs and text.strip()
             and pairs[tid]["kind"] == "insert"}
    edits = []
    for tid, text in rulings.items():
        form = pairs.get(tid)
        if form is None:
            raise ValueError(
                f"form {tid} is no longer in the tab, so its ruling cannot "
                f"be applied; nothing was landed")
        form_grammar.assert_no_pending_markers("", text)
        end = form["end"] - 2
        edits.append((end - len(form["new"]), end, text))
    for start, end, text in sorted(edits, reverse=True):
        marked = marked[:start] + text + marked[end:]
    return marked, order


def restore_emptied_forms(marked: str, replaces: list[dict]) -> str:
    """`marked` with each replacement the author turned down by deleting
    its green half (`<<old>>{{}}`, or a bare `<<old>>`) put back to its
    old text, so the settle reads a decline and not a rewording to
    nothing."""
    from .gdocs import rendered_text

    for t in replaces:
        old = re.escape(t["proposed_old"])
        marked = re.sub(
            r"(?:~~)*<<" + old + r">>(?:~~)*(?:\{\{\s*\}\}|(?!~~|\{\{))",
            lambda m, t=t: t["proposed_old"], marked, count=1)

    # Emptied (or bare) forms whose old half is only the export's
    # emphasis wrapping of proposed_old — the exact regex above misses
    # `<<*term*>>{{}}`. Restore the staged old so decline keeps the
    # passage instead of leaving markers or, after rendered matching in
    # final_text_from_marked, deleting it for an empty green half.
    emptied = []
    for form in form_grammar.pending_forms(marked):
        if form["kind"] != "replace" or (form["new"] or "").strip():
            continue
        hit = next((t for t in replaces
                    if rendered_text(form["old"])
                    == rendered_text(t["proposed_old"])), None)
        if hit is not None:
            emptied.append((form["start"], form["end"], hit["proposed_old"]))
    for start, end, text in sorted(emptied, reverse=True):
        marked = marked[:start] + text + marked[end:]
    return marked


def _rule_external_marked(marked: str, replaces: list[dict],
                          inserts: list[dict],
                          known: dict[str, int] | None = None,
                          foreign: list[dict] = ()
                          ) -> tuple[str, dict]:
    """The part of an outside caller's resolve that the shared settle
    steps do not cover, done on the marked text BEFORE they run.

    Additions. Pair each addition with its own form — the same new text
    first, then the closest reworded one — and unwrap in place.
    `form_grammar.pending_forms` already lists own-line insertions only (inline
    author braces are not forms). An addition whose form is gone, or
    emptied, is a decline; one whose braces the author removed by hand,
    text kept, is an acceptance.

    Replacements the author turned down by deleting the green half:
    `<<old>>{{}}` and a bare `<<old>>` are put back to `old`, so the
    shared steps read them as the old text restored — a decline — and
    not as a rewording to nothing, or as stray markers.

    Another producer's forms (`foreign` records) are never paired with
    these additions, and an addition whose form is gone counts as kept
    only when its words stand in the tab's own text, not inside another
    open form.

    Returns (marked, {thread id: (verdict, final)}) for the additions
    alone; the replacements are still forms, or plain old text, in the
    returned marked text."""
    from .gdocs import foreign_form_starts

    def flat(s: str) -> str:
        return " ".join(s.split())

    marked = restore_emptied_forms(marked, replaces)

    theirs = foreign_form_starts(marked, list(replaces) + list(inserts),
                                 list(foreign))
    forms = [f for f in form_grammar.pending_forms(marked)
             if f["kind"] == "insert" and f["start"] not in theirs]
    # `known`: additions already paired by their place (a ruling made off
    # the tab, `rule_forms_in_marked`); the rest are paired by text.
    pairs = {tid: forms[i] for tid, i in (known or {}).items()
             if i < len(forms) and forms[i]["new"].strip()}
    taken = [f["start"] for f in pairs.values()]
    pairs.update(_pair_insert_forms(
        [f for f in forms if f["start"] not in taken],
        [t for t in inserts if t["id"] not in pairs]))
    # Unwrap the paired forms and drop the emptied ones, last to first.
    edits = [(f["start"], f["end"], f["new"]) for f in pairs.values()]
    edits += [(f["start"], f["end"], "") for f in forms
              if not f["new"].strip()]
    for start, end, replacement in sorted(edits, reverse=True):
        marked = marked[:start] + replacement + marked[end:]
    # The tab's own text: every form still standing (another producer's)
    # read as its old half, its additions dropped.
    plain = flat(form_grammar.strip_pending(marked)[0])
    ruled: dict[str, tuple[str, str | None]] = {}
    for t in inserts:
        form = pairs.get(t["id"])
        if form is None:
            kept = flat(t["proposed_new"]) in plain
            ruled[t["id"]] = ("accepted", None) if kept else ("declined",
                                                              None)
        elif form["new"] == t["proposed_new"]:
            ruled[t["id"]] = ("accepted", None)
        else:
            ruled[t["id"]] = ("modified", form["new"])
    return marked, ruled


def resolve_revisions(db: Database, manuscript: dict, file: str,
                      origin: str, service, docs_service,
                      config: dict | None = None,
                      rulings: dict[str, str] | None = None) -> dict:
    """Read `file`'s tab back and land every form `origin` still has out
    there, with the standing semantics: a form left alone is accepted;
    an edited `{{new}}` half wins (modified); a form emptied, deleted,
    or put back to its old text is a decline. One file per call —
    resolving accepts whatever the author left untouched, so doing that
    across tabs they have not read is the caller's own loop and its own
    choice.

    ONLY the named caller's forms are resolved. Any other form in the
    tab — another caller's, a pass's, a margin proposal — stays as it
    is in the tab, and the local file keeps its OLD half, as it always
    has until that producer's own resolve.

    The steps are the ones every pass repeats (`tab_marked_markdown` →
    `passes.final_text_from_marked` → `passes.record_resolution` →
    `_write_resolved_text` → a collect under NO episode), with the
    additions ruled first (`_rule_external_marked`). Evidence is
    `external_edit`. No model is called: no summary rebuild, no
    learnings distiller.

    Then the tab is cleared, as `directives.resolve` does: a rebuild
    push when these were the only forms in it, and otherwise
    `gdocs.settle_forms_in_tab`, which takes out these forms alone.
    `tab_still_marked` says whether that worked; when it did not, the
    local file is still right and the reason is in `warnings`.

    Nothing lands when the tab is `missing` or in `conflict`: the result
    carries the state, `landed` False, and each revision's verdict
    `None`. With no forms of this origin out, the call makes no Google
    call and returns `state` None and an empty list.

    Returns {"file", "origin", "state", "landed", "revisions": [{"id",
    "index", "old", "new", "note", "anchor_paragraph", "verdict",
    "final"}], "accepted", "modified", "declined", "version_no", "url",
    "tab_still_marked", "warnings"}. `new` is what was proposed;
    `final` is the author's wording for a `modified` revision (None when
    they folded it into other prose and it cannot be located), else
    None.

    A cut (`stage_revisions`) that is accepted leaves the text with the
    line it empties. While another caller's forms are in the tab nothing
    lands for a caller with a cut out: those forms keep the tab from being
    rebuilt, and settling in place would leave the cut's mark in it.

    `rulings` (thread id → text) are rulings made somewhere other than the
    tab (the Merge forms page): before anything is read for landing, each
    named form's green half is taken as that text, exactly as if the
    author had typed it there ('' declines). See `rule_forms_in_marked`.
    A ruling whose form is gone from the tab lands nothing."""
    from . import gdocs
    origin = (origin or "").strip()
    mid = manuscript["id"]
    rel = _resolve_relpath(manuscript, file)
    written = _external_threads(db, mid, rel, origin)

    def meta_of(t: dict) -> dict:
        return loads(t.get("metadata"), {}) or {}

    result: dict = {
        "file": rel, "origin": origin, "state": None, "landed": False,
        "revisions": [{
            "id": t["id"], "index": meta_of(t).get("index"),
            "old": t["proposed_old"], "new": t["proposed_new"],
            "note": t["note"],
            "anchor_paragraph": meta_of(t).get("anchor_paragraph"),
            "verdict": None, "final": None}
            for t in sorted(written,
                            key=lambda t: meta_of(t).get("index") or 0)],
        "accepted": 0, "modified": 0, "declined": 0, "version_no": None,
        "url": None, "tab_still_marked": bool(written), "warnings": []}
    if not written:
        result["warnings"].append(
            f"no {origin} forms are out in {rel}'s tab — nothing to "
            f"resolve.")
        return result
    # Paragraph spacing first: a tab whose staged additions carry none
    # exports them as one paragraph with hard breaks (see
    # gdocs.write_pending_forms), and this heals a tab staged before that
    # was known.
    try:
        _links = (loads(db.one("SELECT metadata FROM manuscripts WHERE id = ?",
                               (manuscript["id"],))["metadata"], {})
                  .get("gdocs") or {})
        _tab = (_links.get(rel) or {}).get("tab_id")
        if _links.get("_master_id") and _tab:
            gdocs.apply_tab_spacing(docs_service, _links["_master_id"], _tab,
                                    gdocs.doc_spacing(manuscript))
    except Exception:  # noqa: BLE001 — the read below reports what it finds
        pass
    fetched = gdocs.tab_marked_markdown(db, manuscript, rel, service,
                                        docs_service)
    result["state"] = fetched["state"]
    if fetched["state"] == "missing":
        result["warnings"].append(
            f"'{rel}' has no matching section in the master Doc export — "
            f"the tab these forms were written to is gone.")
        return result
    if fetched["state"] == "conflict":
        result["warnings"].append(
            f"'{rel}' changed both locally and in the Doc since the last "
            f"sync — nothing was landed. Compare them by hand, then "
            f"resolve again.")
        return result
    result["warnings"] += list(fetched["marker_warnings"])
    if fetched["state"] == "local_ahead":
        result["warnings"].append(
            f"'{rel}' was edited locally while its forms were out (or a "
            f"push held a paragraph for an open comment); that local edit "
            f"is kept beside what landed.")

    replaces = [t for t in written if t["proposed_old"]]
    inserts = [t for t in written if not t["proposed_old"]]
    foreign = foreign_records(db, mid, rel, written)
    marked, known = fetched["marked"], None
    cuts = any(meta_of(t).get("cut") for t in written)
    if cuts and any(r["state"] == "written" for r in foreign):
        result["warnings"].append(
            f"'{rel}' has another caller's forms out beside a proposed cut; "
            f"settle those first, then resolve again. Nothing was landed.")
        return result
    if rulings:
        try:
            marked, known = rule_forms_in_marked(marked, written, rulings,
                                                 foreign)
        except ValueError as err:
            result["warnings"].append(str(err))
            return result
    marked, ruled = _rule_external_marked(marked, replaces, inserts, known,
                                          foreign)
    final, forms = passes.final_text_from_marked(
        marked, written=replaces, kinds=("replace",),
        local=(Path(manuscript["path"]) / rel).read_text(encoding="utf-8"))
    # Whatever is still a form now is somebody else's. A replacement has
    # just collapsed to its old half; an insertion that is a paragraph
    # of its own is dropped the way a pull drops it, and braces the
    # author wrote inside a sentence stay.
    final = form_grammar.strip_pending(final)[0]
    # A local edit the tab has not seen (a paragraph a push held for an
    # open comment, or an edit made while the forms were out) is kept
    # beside the resolved text, as the doors' resolves keep it: writing
    # the tab's text over the file reverted it, with only a warning to
    # show (2026-10-30, discernment.md).
    try:
        final = _door_final_text(rel, fetched, final,
                                 Path(manuscript["path"]) / rel,
                                 "revise resolve")
    except ValueError as err:
        result["warnings"].append(str(err))
        return result
    # The record is matched against the text with the cut marks in it.
    landing = form_grammar.take_out_cuts(final) if cuts else final

    # Snapshot whatever is on disk before it is overwritten (ambient:
    # an uncollected local edit predates this verb and is the author's).
    path = Path(manuscript["path"]) / rel
    with contextlib.redirect_stdout(io.StringIO()):
        collect(db, manuscript, config or {}, source="pre-external-resolve")
    for t in inserts:
        verdict, wording = ruled[t["id"]]
        if verdict == "modified":
            meta = meta_of(t)
            meta.setdefault("original_new", t["proposed_new"])
            db.update("doc_threads", t["id"],
                      {"state": "cleaned", "proposed_new": wording,
                       "metadata": json.dumps(meta)})
            passes._edit_evidence(
                db, mid, dict(t, proposed_new=wording,
                              metadata=json.dumps(meta)),
                "revised", evidence_type=EXTERNAL_EVIDENCE)
        else:
            db.update("doc_threads", t["id"], {
                "state": "cleaned" if verdict == "accepted" else "declined"})
            passes._edit_evidence(
                db, mid, t,
                "resolved" if verdict == "accepted" else "declined",
                evidence_type=EXTERNAL_EVIDENCE)
    passes.record_resolution(db, mid, rel, forms,
                             origin_type=EXTERNAL_ORIGIN,
                             evidence_type=EXTERNAL_EVIDENCE,
                             final_text=final, threads=replaces)
    gdocs._write_resolved_text(path, Path(manuscript["path"]), landing)
    # NO episode: landing staged revisions is not work toward whatever
    # goal the author happens to have open (filter-pass design §1.8).
    with contextlib.redirect_stdout(io.StringIO()):
        after = collect(db, manuscript, config or {},
                        source="external-resolve", episode=NO_EPISODE)
    result["landed"] = True
    result["version_no"] = after.get("version_no")

    outcomes = []
    # In document order (the anchor, then the caller's own order), which
    # is the order `settle_forms_in_tab` wants its outcomes in.
    for row in sorted(result["revisions"],
                      key=lambda r: (r["anchor_paragraph"] or 0,
                                     r["index"] or 0)):
        fresh = dict(db.one("SELECT * FROM doc_threads WHERE id = ?",
                            (row["id"],)))
        meta = meta_of(fresh)
        if fresh["state"] != "cleaned":
            row["verdict"] = "declined"
        elif meta.get("final_unlocated"):
            row["verdict"] = "modified"
        elif fresh["proposed_new"] != row["new"]:
            row["verdict"], row["final"] = "modified", fresh["proposed_new"]
        else:
            row["verdict"] = "accepted"
        result[row["verdict"]] += 1
        outcomes.append({
            "old": row["old"],
            "new": ("" if row["verdict"] == "declined" and not row["old"]
                    else fresh["proposed_new"]),
            "keep": "old" if row["verdict"] == "declined" else "new"})

    # The tab. A rebuild push clears every marker at once, and is held
    # while another producer's forms are still out — rightly, since it
    # would wipe them. Then, or when the push cannot go (a paragraph
    # diff that meets a margin proposal), these forms alone come out.
    links = gdocs.doc_status(db, manuscript)
    result["url"] = gdocs.tab_url(links.get("_master_id"),
                                  (links.get(rel) or {}).get("tab_id"))
    others = gdocs.forms_pending(db, mid, rel)
    pushed = None
    if not others:
        try:
            out = gdocs.push_doc(db, manuscript, rel, service=service,
                                 docs_service=docs_service)
            pushed = True
            result["warnings"] += _held_warnings(rel, out)
        except Exception as err:                        # noqa: BLE001
            pushed = str(err)
    if pushed is True:
        result["tab_still_marked"] = False
        return result
    try:
        # In place, an accepted cut would leave its mark as text; its form
        # stays in the tab until the push that takes it out.
        faults = (["a cut is taken out by a push only"] if cuts else
                  gdocs.settle_forms_in_tab(db, manuscript, rel, outcomes,
                                            docs_service))
    except Exception as err:                            # noqa: BLE001
        faults = [str(err)]
    if others:
        result["warnings"].append(
            f"{rel}'s tab still carries {others} forms; they were left "
            f"as they are, and only the {origin} forms were taken out.")
    if faults:
        result["warnings"].append(
            "the resolve landed locally but the tab still shows some of "
            "its forms (" + "; ".join(
                faults + ([pushed] if isinstance(pushed, str) else []))
            + f") — 'doc push {rel}' clears them once the tab's other "
              f"forms are settled.")
    else:
        result["tab_still_marked"] = False
    return result


# --------------------------------------------------------------------
# An outside caller's own record. Two doors so that a caller never
# writes AuthorLM's tables itself (ytlm's metalm conformance,
# nagarkar/ytlm#23): settings it keeps on a manuscript, and taking back
# what it staged on one tab. `outstanding_revisions` is the count it
# plans against. outside-caller-design.md §6a.
# --------------------------------------------------------------------

CALLERS_KEY = "callers"


def _caller_name(origin: str) -> str:
    origin = (origin or "").strip()
    if not origin:
        raise ValueError("an outside caller names itself: origin is empty")
    return origin


def _metadata_row(db: Database, manuscript: dict) -> dict:
    """`manuscripts.metadata` as it stands in the row, decoded."""
    row = db.one("SELECT metadata FROM manuscripts WHERE id = ?",
                 (manuscript["id"],))
    return loads((row["metadata"] if row else None), {}) or {}


def caller_metadata(db: Database, manuscript: dict, origin: str) -> dict:
    """The settings `origin` keeps on this manuscript, `{}` when none.

    They live in `manuscripts.metadata` under `callers.<origin>`, beside
    the Doc mapping and the extraction switch, and are read from the row,
    never from the caller's dict (those neighbours rewrite the column).
    A caller that wrote them at the top level under its own name before
    this door existed reads them back here too."""
    origin = _caller_name(origin)
    meta = _metadata_row(db, manuscript)
    own = (meta.get(CALLERS_KEY) or {}).get(origin)
    if own is None and isinstance(meta.get(origin), dict):
        own = meta[origin]
    return dict(own or {})


# Callers that kept their settings at the top level of the column, under
# their own name, before `callers` existed (`caller_metadata` reads them).
LEGACY_CALLERS = ("ytlm", "beelm", "corpuslm")


def outside_callers(db: Database, manuscript: dict) -> list[str]:
    """The outside callers that keep settings on this manuscript, sorted;
    empty for the owner's own books. Read from the row: a manuscript kept
    by ytlm or beelm (through corpuslm) is one whose metadata names its
    caller. The extraction switch is no test, since the owner turns it
    off on books of their own."""
    meta = _metadata_row(db, manuscript)
    names = {name for name, own in (meta.get(CALLERS_KEY) or {}).items()
             if isinstance(own, dict)}
    names.update(name for name in LEGACY_CALLERS
                 if isinstance(meta.get(name), dict))
    return sorted(names)


def set_caller_metadata(db: Database, manuscript: dict, origin: str,
                        values: dict) -> dict:
    """Merge `values` into `origin`'s settings on this manuscript, key by
    key, and return the merged settings. Nothing else in the column is
    touched; settings found at the top level (see `caller_metadata`) are
    moved under `callers` by this first write."""
    origin = _caller_name(origin)
    own = caller_metadata(db, manuscript, origin)
    own.update(values or {})
    meta = _metadata_row(db, manuscript)
    if isinstance(meta.get(origin), dict):
        meta.pop(origin)
    meta.setdefault(CALLERS_KEY, {})[origin] = own
    encoded = json.dumps(meta)
    db.update("manuscripts", manuscript["id"], {"metadata": encoded})
    manuscript["metadata"] = encoded
    return dict(own)


def outstanding_revisions(db: Database, manuscript: dict,
                          origin: str) -> dict[str, int]:
    """file → how many of `origin`'s staged revisions are still out
    (`written`: neither landed by `resolve_revisions` nor withdrawn).
    Files with none are absent. Counts the threads, so a form whose
    braces the author removed by hand still counts until the resolve."""
    origin = _caller_name(origin)
    counts: dict[str, int] = {}
    rows = db.all(
        "SELECT file, metadata FROM doc_threads WHERE manuscript_id = ? "
        "AND origin_type = ? AND state = 'written'",
        (manuscript["id"], EXTERNAL_ORIGIN))
    for r in rows:
        if (loads(r["metadata"], {}) or {}).get("origin") == origin:
            counts[r["file"]] = counts.get(r["file"], 0) + 1
    return counts


def withdraw_revisions(db: Database, manuscript: dict, file: str,
                       origin: str, service, docs_service,
                       ids=None) -> list[dict]:
    """Take back every revision `origin` has out on `file`, form and
    record together (nagarkar/authorllm#639): each form is taken out of
    the tab in place, keeping the old text (no rebuild, so no margin
    comment is lost), and only a thread whose form is then gone from the
    tab is closed as `withdrawn`. A form that could not be taken out
    keeps its record `written`, so the two never part; it is left out of
    the list returned. Returns `{"id", "old", "new", "note"}` per thread
    withdrawn, in staging order (`[]` when none). Another producer's
    threads and forms are left alone. Only an unknown file or an empty
    `origin` raises. The local file is not touched: it never took the
    forms. `ids` narrows it to those records (a drifted one named by
    `reconcile_revisions`, to be staged again); an id that is not one of
    `origin`'s open records on `file` raises ValueError."""
    from . import gdocs

    origin = _caller_name(origin)
    rel = _resolve_relpath(manuscript, file)
    mine = _external_threads(db, manuscript["id"], rel, origin)
    if ids:
        known = {t["id"] for t in mine}
        stray = [i for i in ids if i not in known]
        if stray:
            raise ValueError(
                f"not an open {origin} record on {rel}: {', '.join(stray)}")
        mine = [t for t in mine if t["id"] in set(ids)]
    if not mine:
        return []
    gdocs.settle_forms_in_tab(
        db, manuscript, rel,
        [{"old": t.get("proposed_old") or "",
          "new": t.get("proposed_new") or "", "keep": "old"}
         for t in sorted(mine, key=lambda t: (loads(t.get("metadata"), {})
                                               or {}).get(
                                                   "anchor_paragraph") or 0)],
        docs_service, record_base=False)
    marked = gdocs.tab_marked_markdown(db, manuscript, rel, service,
                                       docs_service).get("marked") or ""
    still = gdocs.unpaired_forms(db, manuscript, rel, marked)["records"]
    still_ids = {r["id"] for r in still}
    gone = []
    with db.transaction():
        for t in mine:
            if t["id"] not in still_ids:
                # Its form still stands in the tab: the record stays too.
                continue
            db.update("doc_threads", t["id"], {"state": "withdrawn"})
            gone.append({"id": t["id"], "old": t.get("proposed_old"),
                         "new": t.get("proposed_new"),
                         "note": t.get("note")})
    return gone
