"""AuthorLM CLI — the single orchestrator (RFC AuthorLM §23.9).

Linear capability sequence, pure functions between stages, every stage
producing an inspectable artifact in SQLite:

    collect() → build_transitions() → build_episodes() → retrieve()
             → infer_intent() → learn() → generate_guidance()
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import sys
import textwrap
from pathlib import Path

from . import api
from . import clients
from . import concepts as cg
from . import terms
from . import critique as crit
from . import beliefs as bel
from . import sessions as ses
from . import triage as triage_service
from . import ui
from .briefing import build_briefing
from . import beliefs as bel_mod
from . import paths as paths_mod
from .db import Database, ko_fields, loads
from .guidance import INTENT_KINDS, generate_guidance, intent_coverage_notes
from .llm import LLMClient
from .normalize import clamp
from .pronunciations import parse_cast
from . import revisions as _revisions
from .revisions import collect_revision, detect_transitions


def _workspace(args) -> Path:
    return Path(args.workspace).resolve()


def _open_db(args) -> Database:
    """Open the workspace database, or decide what a missing one means.

    The database file is the tell, not the directory (macOS leaves an
    empty folder under /Volumes after an unclean unmount). What to do
    when it is absent depends on where the workspace came from:

    - `.env` pointer or exported variable: a standing claim that a
      database lives there. Missing means the volume is not mounted, or
      the pointer is stale. Refuse; never offer to create — saying yes
      one morning with the drive unplugged would fork the data.
    - explicit `-w`: `init` may bootstrap there (that is what `-w … init`
      means, and what every test fixture does); any other verb refuses.
    - default home, no pointer: a fresh checkout. On a terminal, ask
      permission and a location, record it in `.env`, create. Otherwise
      refuse and name `authorlm setup`.
    """
    source = getattr(args, "workspace_source", "flag")
    path = api.db_path(str(_workspace(args)))
    if path.exists():
        return api.open_db(str(_workspace(args)))
    if source == "env":
        sys.exit(f"error: .env points AUTHORLM_WORKSPACE at {_workspace(args)} "
                 f"but there is no database at {path}.\n"
                 "If it lives on an external volume, mount it and retry. "
                 "To start a new database elsewhere: authorlm setup --workspace DIR")
    if source == "flag":
        if args.command == "init":
            return api.open_db(str(_workspace(args)), create=True)
        sys.exit(f"error: no database at {path}.\n"
                 "Check the path, or run 'init' with this --workspace to start one.")
    if not sys.stdin.isatty():
        sys.exit(f"error: no database at {path} and no AUTHORLM_WORKSPACE in "
                 f"{paths_mod.env_path()}.\nRun: authorlm setup --workspace DIR")
    print(f"No AuthorLM database found (looked at {path}).")
    if not _ask_yes("Create a new one?"):
        sys.exit("Nothing created. Run 'authorlm setup --workspace DIR' when ready.")
    chosen = input(f"Where should it live? [{_workspace(args)}] ").strip() or str(_workspace(args))
    return _setup_workspace(Path(chosen).expanduser().resolve())


def _ask_yes(question: str) -> bool:
    return input(f"{question} [y/N] ").strip().lower() in ("y", "yes")


def _setup_workspace(workspace: Path) -> Database:
    """Record `workspace` as this checkout's AUTHORLM_WORKSPACE and create
    its database. The pointer is written first so a crash between the
    two leaves a pointer to an empty directory (which the guard reports)
    rather than an orphan database nothing points at."""
    env_file = paths_mod.set_env_value(paths_mod.WORKSPACE_ENV, str(workspace))
    db = api.open_db(str(workspace), create=True)
    print(f"Database created at {db.path}")
    print(f"Recorded AUTHORLM_WORKSPACE={workspace} in {env_file}")
    return db


def cmd_setup(args):
    """Point this checkout at a workspace and create its database.

    Non-interactive when --workspace is given; asks otherwise. With a
    database already there, only the pointer is (re)written — so moving
    a workspace is: copy the directory, run setup with the new path."""
    workspace = _workspace(args) if args.workspace_source == "flag" else None
    if workspace is None:
        if not sys.stdin.isatty():
            sys.exit("usage: authorlm setup --workspace DIR")
        default = Path.home()
        chosen = input(f"Where should the workspace live? [{default}] ").strip()
        workspace = Path(chosen).expanduser().resolve() if chosen else default
    path = api.db_path(str(workspace))
    if path.exists():
        env_file = paths_mod.set_env_value(paths_mod.WORKSPACE_ENV, str(workspace))
        print(f"Using existing database at {path}")
        print(f"Recorded AUTHORLM_WORKSPACE={workspace} in {env_file}")
        return
    if not args.no_questions and sys.stdin.isatty() and not _ask_yes(
            f"No database at {path}. Create it?"):
        sys.exit("Nothing created.")
    _setup_workspace(workspace)


def _load_config(args) -> dict:
    """Load the project's config.toml (native # comments, stdlib tomllib)
    and populate the environment from .env first, so every key lookup
    downstream sees the same environment. Config holds decisions; .env
    holds secrets (authorlm/paths.py)."""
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


def _manuscript(db: Database, args) -> dict:
    name = getattr(args, "manuscript", None)
    if name:
        row = db.one("SELECT * FROM manuscripts WHERE name = ?", (name,))
        if not row:
            sys.exit(f"error: no manuscript named '{name}'. Run 'init' first.")
        return dict(row)
    rows = db.all("SELECT * FROM manuscripts")
    if not rows:
        sys.exit("error: no manuscript registered. Run 'init --name <name> --path <dir>' first.")
    if len(rows) > 1:
        names = ", ".join(r["name"] for r in rows)
        command = getattr(args, "command", "<command>")
        sys.exit(
            f"error: multiple manuscripts ({names}).\n"
            f"Add -m <name>, e.g.: authorlm {command} -m {rows[0]['name']}"
        )
    return dict(rows[0])


def _require_session(db: Database, manuscript: dict) -> dict:
    session = ses.active_session(db, manuscript["id"])
    if not session:
        sys.exit("error: no active session. Run 'session start' first.")
    return dict(session)


# ---------------------------------------------------------------- commands

def _report_llm(llm: LLMClient) -> None:
    line = llm.stats_line()
    if line:
        print(ui.dim(line))


def cmd_init(args):
    db = _open_db(args)
    path = Path(args.path).resolve()
    try:
        row = api.register_manuscript(
            db, args.name, str(path), author=args.author,
            copyright_owner=args.copyright_owner,
            paperback_isbn=args.paperback_isbn,
            hardcover_isbn=args.hardcover_isbn,
            extraction=args.extraction != "off")
    except ValueError as err:
        sys.exit(f"error: {err}.")
    print(f"Registered manuscript '{args.name}' at {path}")
    from . import illus as _illus

    pin = _illus.ensure_pin(path, _load_config(args))
    print(f"Illustration pin: {pin['model']}"
          + (f" {pin['image_size']}" if pin["image_size"] else "")
          + f" → {_illus.ILLUS_DIR}/{_illus.PIN_FILE} (stamped from "
          "config.toml [illustrations]; owned by the manuscript from now on)")
    if args.extraction == "off":
        print(ui.dim("Concept extraction is off for this manuscript "
                     "(--extraction off); 'manuscript set --extraction on' "
                     "turns it back on."))
    else:
        print(ui.dim("The Concept Graph is mined on request: 'authorlm "
                     "extract --native' when you want a fresh one."))
    print("Next: 'session start', then 'intent declare \"...\"', then 'collect'.")


def cmd_manuscript(args):
    """Show or update the publication identity of a manuscript."""
    db = _open_db(args)
    manuscript = _manuscript(db, args)
    if args.action == "set":
        try:
            identity = api.update_manuscript_metadata(
                db, manuscript, author=args.author,
                copyright_owner=args.copyright_owner,
                paperback_isbn=args.paperback_isbn,
                hardcover_isbn=args.hardcover_isbn,
                trim_size=args.trim_size, bleed=args.bleed,
                narrator=args.narrator, publisher=args.publisher,
                copyright_year=args.copyright_year,
                language=args.language,
                extraction=args.extraction,
                document_ids=args.document_ids,
                agent_edits=args.agent_edits)
        except ValueError as err:
            raise SystemExit(f"error: {err}")
    else:
        identity = api.manuscript_metadata(manuscript)
    if getattr(args, "json", False):
        # For other tools (publishinglm's books table keys on the id and shows the
        # title): the identity plus the export title and subtitle.
        import json as _json

        from . import export as _export

        settings = _export.load_settings(manuscript)
        print(_json.dumps({**identity,
                           "title": settings.get("title") or identity["name"],
                           "subtitle": settings.get("subtitle", "") or ""}))
        return
    print(f"Manuscript: {identity['name']}")
    print(f"  id: {identity['id']}")
    print(f"  path: {identity['path']}")
    print(f"  author: {identity['author'] or '(not set)'}")
    print("  copyright_owner: "
          f"{identity['copyright_owner'] or '(not set)'}")
    print(f"  copyright_year: {identity['copyright_year'] or '(not set)'}")
    print(f"  publisher: {identity['publisher'] or '(not set)'}")
    print(f"  narrator: {identity['narrator'] or '(not set)'}"
          + ("" if identity["narrator"] else "  — needed by 'audio export'"))
    print(f"  language: {identity['language'] or '(not set, en assumed)'}")
    print("  paperback_isbn: "
          f"{identity['paperback_isbn'] or '(not set)'}")
    print("  hardcover_isbn: "
          f"{identity['hardcover_isbn'] or '(not set)'}")
    print(f"  trim_size: {identity['trim_size'] or '(not set)'}"
          + ("" if identity["trim_size"] else
             "  — needed by 'export pdf --profile book'"))
    print(f"  bleed: {'yes' if identity['bleed'] else 'no'}")
    from .extraction import manuscript_extraction_enabled

    if not manuscript_extraction_enabled(db, manuscript):
        print("  extraction: off for this manuscript  — "
              "'manuscript set --extraction on' turns it back on")
    from . import docs as _docs

    if _docs.document_ids_enabled(db, manuscript):
        print("  document_ids: on  — a renamed chapter keeps its records "
              "('doc rename', or a rename on disk at the next collect)")
    else:
        print("  document_ids: off  — a renamed chapter is seen as removed "
              "and added; 'manuscript set --document-ids on' turns it on "
              "(backs up the database first)")
    from . import book as _book

    if _book.agent_edits(db, manuscript) == "direct":
        print("  agent_edits: direct  — in the book workflow, a step that "
              "changes text lands its changes in the chapter file with a "
              "change list ('book changes', 'book revert')")
    else:
        print("  agent_edits: forms  — an agent's edit waits for the author "
              "as a form; 'manuscript set --agent-edits direct' lets the "
              "book workflow's editors land changes with a change list")
    change = identity.get("document_ids")
    if change and change["changed"] and change["enabled"]:
        from . import backup as _backup

        print(f"Document ids turned on for {identity['name']}:")
        print("  backup first: " + (
            change["backup"] or "the newest backup already equals the "
            f"database ({_backup.backup_dir(db.path)})"))
        print(f"  {len(change['seeded'])} document(s) given an id; no "
              "other record was changed.")
        print("  next: authorlm doc rename <file> <new-name>  (or rename "
              "on disk and collect)")
    elif change and change["changed"]:
        print(f"Document ids turned off for {identity['name']}: the "
              "document rows already made are kept; nothing is paired or "
              "carried from here.")


def _manuscript_tables(db: Database) -> list[str]:
    """Every table that carries a manuscript_id column, plus 'manuscripts'
    itself (keyed by 'id' instead). Derived from the live schema rather
    than hand-maintained: the previous hand-written list had drifted 8
    tables behind the schema (critique_passes, doc_comments, doc_threads,
    essay_summaries, illus_proposals, improvement_tasks, knowledge_
    proposals, writeups) by the time it was audited — exactly the kind of
    silent gap a fixed list cannot help but accumulate (ORCH-2)."""
    scoped = sorted(t for t in db._tables()
                    if t != "manuscripts" and "manuscript_id" in db._columns(t))
    return scoped + ["manuscripts"]


def cmd_unregister(args):
    """Clean-slate removal. This is a workspace-management operation for
    prototyping and hermetic tests — it deletes the manuscript's entire
    record, unlike retire/reject which preserve history.

    Untransacted deletes with no backup were a deploy blocker
    (it-f661015221b0): an interruption partway through left a half-purged
    manuscript with no repair path. `backup.run()` gives a way back even
    if the transaction below somehow isn't enough; `db.transaction()`
    makes the purge itself all-or-nothing, so a raw `db.conn.execute`
    loop can no longer leave some tables deleted and others untouched."""
    from . import backup

    db = _open_db(args)
    name = args.name or getattr(args, "manuscript", None)
    if not name:
        sys.exit("usage: unregister <name>  (or: unregister -m <name>)")
    row = db.one("SELECT * FROM manuscripts WHERE name = ?", (name,))
    if not row:
        sys.exit(f"error: no manuscript named '{name}'.")
    mid = row["id"]
    backup.run(db)  # before the first delete — no repair path once these rows are gone
    deleted = {}
    with db.transaction():
        for table in _manuscript_tables(db):
            key = "id" if table == "manuscripts" else "manuscript_id"
            cursor = db.conn.execute(f"DELETE FROM {table} WHERE {key} = ?", (mid,))
            if cursor.rowcount:
                deleted[table] = cursor.rowcount
        # File texts are shared across manuscripts, so they carry no
        # manuscript_id: drop the ones no remaining version holds.
        pruned = _revisions.prune_texts(db)
        if pruned:
            deleted["version_texts"] = pruned
    total = sum(deleted.values())
    detail = ", ".join(f"{table}: {count}" for table, count in deleted.items())
    print(f"Unregistered '{name}' — removed {total} row(s) ({detail}).")
    print("The manuscript files on disk were not touched.")


def _expire_idle_session(db: Database, manuscript: dict, args) -> None:
    """Lazy idle expiry: if the active session has been quiet longer than the
    threshold, close it retroactively at its last activity time — announced,
    with the normal closing pipeline (episode analysis) run."""
    expired = api.expire_idle_session(db, manuscript, _load_config(args))
    if not expired:
        return
    session, last, idle = (
        expired["session"], expired["last_activity"], expired["idle_hours"])
    print(ui.yellow(
        f"Session {session['id']} had been idle for {idle:.1f}h — closed it "
        f"retroactively at its last activity ({last[:16].replace('T', ' ')} UTC)."
    ))
    _analyze_closed_episodes(db, manuscript, args)


def _print_comment_harvest(result: dict) -> None:
    """The comment half of a pull/reconcile report: thread actions, the
    to-address queue, and harvest failures. Shared by 'doc pull' and
    session-start reconcile (it-d469ecbf3999)."""
    for act in result.get("thread_actions", []):
        print(ui.green(
            f"Thread {act['action']}: {act['file']} "
            f"(comment {act['comment_id']})"))
        if act.get("diff"):
            print(ui.dim(f"  modified: {act['diff']}"))
    board = (result.get("threads") or {}).get("counts")
    if board:
        print(ui.dim("Margin threads: " + ", ".join(
            f"{n} {s}" for s, n in sorted(board.items()))))
    reconciled = result.get("comments_reconciled") or []
    if reconciled:
        print(ui.dim(f"{len(reconciled)} comment(s) resolved in the Doc "
                     "since the last pull — local record caught up."))
    comments = result.get("comments") or []
    if comments:
        print(ui.bold(f"Comments to address ({len(comments)}):"))
        essays_shown: set[str] = set()
        for c in comments:
            ctx = c.get("context")
            if ctx and c.get("file") not in essays_shown:
                essays_shown.add(c["file"])
                print(ui.dim(f"  {c['file']} essay summary: "
                             + (ctx["essay_summary"] or "(stale)")))
            print(f"  • [{c['location']}] on \"{c['quote']}\"")
            print(f"    {c['content']}")
            if ctx:
                print(ui.dim(f"    ¶{ctx['paragraph']} §{ctx['section']} "
                             "section summary: "
                             + (ctx["section_summary"] or "(stale)")))
        print(ui.dim(
            "Ingested and left open in the Doc as margin threads. "
            "Address every comment above; when acting on one, "
            "record the author's words verbatim as the "
            "evidence/reason."))
    still = result.get("still_open") or []
    if still:
        print(ui.bold(f"Still open from earlier pulls ({len(still)}):"))
        for c in still:
            print(f"  • [{c['location']}] on \"{c['quote']}\"  ({c['comment_id']})")
            print(f"    {c['content']}")
        if any(c["location"] == "(anchor text gone)" for c in still):
            print(ui.dim("An anchor-text-gone comment no longer shows in the "
                         "Doc's margin (only under Show all comments); "
                         "resolve it once addressed: doc resolve-comments <id>."))
    if result.get("comments_error"):
        print(ui.yellow("warning: comment harvest failed "
                        f"({result['comments_error']}) — "
                        "completed without it."))


def _reconcile_gdocs(db: Database, manuscript: dict, args) -> None:
    """Session-start sync with Google Docs: safe one-sided changes are
    applied automatically; two-sided edits are called out, untouched."""
    from . import gdocs

    config = _load_config(args)
    if not config.get("gdocs", {}).get("reconcile_on_start", True):
        return
    links = gdocs.doc_status(db, manuscript)
    if not links.get("_master_id"):
        return
    try:
        service = gdocs.get_service(config, args.workspace, interactive=False)
        docs_service = gdocs.get_docs_service(config, args.workspace,
                                              interactive=False)
    except ValueError:
        print(ui.dim("A master Google Doc exists but Drive isn't authorized "
                     "here — run 'doc auth' to enable session-start sync."))
        return
    except ModuleNotFoundError as err:
        missing = err.name or str(err)
        print(ui.yellow(
            "warning: session-start Google Docs sync is unavailable "
            f"({missing}) — continuing without "
            "reconcile. Install the gdocs extra to enable it."
        ))
        return
    except Exception as err:
        print(ui.yellow(
            "warning: session-start Google Docs setup failed "
            f"({err}) — continuing without reconcile."
        ))
        return
    try:
        report = gdocs.reconcile(db, manuscript, service,
                                 docs_service=docs_service)
    except Exception as err:
        print(ui.yellow(
            "warning: session-start Google Docs reconcile failed "
            f"({err}) — continuing without reconcile."
        ))
        return
    if report["in_sync"]:
        # Prompt tabs sync in bulk; listing every slug would drown the
        # essay list at session start.
        essays = [f for f in report["in_sync"]
                  if not f.startswith(gdocs.ILLUS_DISPLAY_PREFIX)]
        n_prompts = len(report["in_sync"]) - len(essays)
        parts = essays + ([f"{n_prompts} illustration prompt(s)"]
                          if n_prompts else [])
        print(ui.dim("Google Docs in sync: " + ", ".join(parts)))
    if report["pulled"]:
        print(ui.green("Pulled Doc edits: " + ", ".join(report["pulled"])))
        cmd_collect(args)
    if report["pushed"]:
        print(ui.green("Pushed local edits to Docs: " + ", ".join(report["pushed"])))
    if report.get("pending_push"):
        print(ui.yellow("Local edits awaiting push (Docs API unavailable): "
                        + ", ".join(report["pending_push"])))
    for relpath in report["conflicts"]:
        print(ui.yellow(
            f"CONFLICT: {relpath} changed both locally and in its Google Doc "
            f"— untouched. Reconcile by hand (doc open {relpath} + local "
            f"editor), or 'doc pull {relpath} --force' to take the Doc's side."
        ))
    for relpath in report.get("strip_unparsable", []):
        print(ui.yellow(
            f"HELD: {relpath} is a comic strip whose tab came back with its "
            f"panels run together — not pulled. 'doc push {relpath}' mends "
            f"the tab."))
    if report.get("ignored_tabs"):
        print(ui.dim("Ignoring non-manuscript tab(s): "
                     + ", ".join(report["ignored_tabs"])))
    for item in report["errors"]:
        print(ui.dim(f"warning: could not reconcile {item['file']} "
                     f"({item['error'][:80]})"))
    _print_comment_harvest(report)


def _ensure_session(db, manuscript) -> None:
    """Editorial verbs open a session lazily (ratified 2026-08-11):
    render/rerender/scan and doc push/pull attribute their work to an
    episode without blocking on ceremony. Observation (collect, status,
    the watcher) stays deliberately sessionless — history must never
    have gaps."""
    from . import sessions as ses

    if ses.active_session(db, manuscript["id"]) is None:
        s = ses.start_session(db, manuscript["id"])
        print(ui.dim(f"(opened session {s['id']} — editorial work is "
                     "attributed to it; 'session end' closes it)"))


def cmd_session(args):
    db = _open_db(args)
    manuscript = _manuscript(db, args)
    if args.action == "start":
        _expire_idle_session(db, manuscript, args)
        # Session start must never open blind to work done between
        # sessions — collect BEFORE any Doc reconcile below, so an
        # uncollected local edit can never be destroyed by a base-less
        # Doc pull (BUG-1 / A2). Full report (new chapters, transitions,
        # realizations) so nothing arrives unacknowledged.
        # Virgin manuscripts (no baseline version) keep the classic flow:
        # first collect runs after the author declares their concepts.
        has_baseline = _revisions.latest_version(db, manuscript["id"])
        if has_baseline:
            try:
                opening = api.collect(db, manuscript, _load_config(args),
                                      source="session-open")
                if not opening.get("unchanged"):
                    _print_collect_report(opening)
            except Exception as err:
                print(ui.dim(f"note: opening collect skipped ({err})"))
        _reconcile_gdocs(db, manuscript, args)
        try:
            session = ses.start_session(db, manuscript["id"])
        except ValueError as err:
            sys.exit(f"error: {err}")
        print(f"Session {session['id']} started for '{manuscript['name']}'.\n")
        backup_result = session.get("backup") or {}
        if not backup_result.get("ok", True):
            print(ui.yellow(f"warning: knowledge-store backup failed "
                             f"({backup_result.get('error')}) — no fresh "
                             "backup was taken this session."))
        _print_briefing(db, manuscript)
        print("\nDeclare your objective: intent declare \"...\"")
    else:  # end
        try:
            session = ses.end_session(db, manuscript["id"])
        except ValueError as err:
            sys.exit(f"error: {err}")
        print(f"Session {session['id']} ended.")
        _analyze_closed_episodes(db, manuscript, args)
        briefing = build_briefing(db, manuscript["id"], since=session["started_at"])
        velocity = briefing["learning_velocity"]
        print(
            "Learning this session — evidence: {new_evidence}, beliefs changed: "
            "{beliefs_changed}, seeded: {beliefs_seeded}, concepts realized: "
            "{concepts_realized}, edges inferred: {edges_inferred}".format(**velocity)
        )


def _print_briefing(db: Database, manuscript: dict):
    briefing = build_briefing(db, manuscript["id"])
    print(ui.header("═══ Session-Opening Learning Briefing ═══"))
    fresh = briefing["since"] == "1970-01-01T00:00:00Z"
    empty = not any([
        briefing["belief_changes"], briefing["new_beliefs"],
        briefing["realized_concepts"], briefing["unconfirmed_concepts"],
        briefing["inferred_edges"], briefing["outstanding_questions"],
        briefing["focus_areas"], briefing["active_intents"],
        briefing["active_writeups"],
    ])
    if fresh and empty:
        print(ui.dim("First session — nothing learned yet."))
    elif fresh:
        print(ui.dim("First look at this manuscript."))
    else:
        print(ui.dim(f"Since your last session ({briefing['since'][:16].replace('T', ' ')} UTC)."))

    if briefing["active_writeups"]:
        # First, and yellow: the file named here is truncated on disk and
        # half-rebuilt. Everything else in the briefing is knowledge; this
        # is the state of the manuscript itself.
        print(ui.yellow("\nOpen writeups — these files are truncated on disk "
                        "and rebuilding one accepted beat at a time:"))
        for writeup in briefing["active_writeups"]:
            pending = (" · a draft awaits your verdict"
                       if writeup["proposal_pending"] else "")
            print(f"  • {ui.bold(writeup['file'])} — {writeup['progress']}"
                  f"{pending} "
                  + ui.dim(f"[{writeup['id'][:8]} · intent "
                           f"{writeup['intent_id'][:8]}]"))
        print(ui.dim("  → resume: write status   ·   "
                     "restore the old text: write abandon"))

    if briefing["belief_changes"]:
        print(ui.bold("\nBeliefs strengthened/weakened:"))
        for change in briefing["belief_changes"]:
            print(
                f"  • \"{ui.bold(change['statement'])}\" [{change['status']}] "
                f"confidence {change['confidence']} "
                + ui.dim(f"(+{change['delta_supporting']}/-{change['delta_contradicting']} this period; "
                         f"{change['supporting']}+ / {change['contradicting']}- total)")
            )
    if briefing["new_beliefs"]:
        print(ui.bold("\nNewly seeded candidate beliefs (from your explanations):"))
        for belief in briefing["new_beliefs"]:
            print(f"  • \"{belief['statement']}\" "
                  + ui.dim(f"[{belief['status']}, confidence {belief['confidence']}]"))

    if briefing["realized_concepts"]:
        nodes = briefing["realized_concepts"]
        print(ui.bold(f"\nConcept Graph — newly realized ({len(nodes)}):"))
        for node in nodes[:12]:
            print(f"  • {ui.green(node['name'])} (introduced in {node['introduced_in']})")
        if len(nodes) > 12:
            print(ui.dim(f"  … and {len(nodes) - 12} more (concept list)."))

    if briefing["unconfirmed_concepts"]:
        nodes = briefing["unconfirmed_concepts"]
        print(ui.bold(f"\nExtracted concepts awaiting your confirmation ({len(nodes)}):"))
        by_kind: dict[str, list[str]] = {}
        for node in nodes:
            by_kind.setdefault(node["kind"], []).append(node["name"])
        for kind, names in sorted(by_kind.items(), key=lambda kv: -len(kv[1])):
            shown = ", ".join(names[:8]) + (f", … +{len(names) - 8}" if len(names) > 8 else "")
            print(f"  {kind} ({len(names)}): {shown}")
        print(ui.dim("  → review quickly: concept triage   ·   "
                     "bulk: concept confirm --all / --all-kind <kind>"))

    if briefing["proposals"]:
        rows = briefing["proposals"]
        print(ui.bold(f"\nProposals against settled knowledge ({len(rows)}):"))
        for row in rows[:8]:
            print(f"  {ui.dim('[' + row['id'][:8] + ']')} "
                  f"({ui.cyan(row['kind'])}) {row['summary']}")
        if len(rows) > 8:
            print(ui.dim(f"  … and {len(rows) - 8} more."))
        print(ui.dim("  → proposal review · proposal accept|dismiss <id>"))

    if briefing["inferred_edges"]:
        edges = briefing["inferred_edges"]
        print(ui.bold(f"\nInferred relationships awaiting your confirmation ({len(edges)}):"))
        for edge in edges[:10]:
            support = f"  ×{edge['support']}" if edge["relation"] == "co_occurs" else ""
            print(
                f"  {ui.dim('[' + edge['id'][:8] + ']')} "
                f"{edge['from_name']} —{ui.cyan(edge['relation'])}→ {edge['to_name']}"
                + ui.dim(support)
            )
        if len(edges) > 10:
            print(ui.dim(f"  … and {len(edges) - 10} more (concept list shows all)."))
        print(ui.dim("  → review quickly: concept triage --edges   ·   "
                     "one-off: concept confirm <id> <relation> / concept reject-edge <id>"))

    if briefing["contradictions"]:
        print(ui.bold("\nContradictions (rejected suggestions since last session):"))
        for item in briefing["contradictions"]:
            note = f" — \"{item['explanation']}\"" if item["explanation"] else ""
            print(f"  • {ui.yellow('Rejected:')} {ui.shorten(item['suggestion'], 80)}{note}")

    if briefing["outstanding_questions"]:
        print(ui.bold("\nOutstanding questions:"))
        for q in briefing["outstanding_questions"]:
            print(
                f"  {ui.dim('[' + q['belief_id'][:8] + ']')} "
                f"On \"{ui.shorten(q['statement'], 50)}\": {q['question']}"
            )
        print(ui.dim("  → answer: belief answer <id> \"...\""))

    if briefing["active_intents"]:
        print(ui.bold("\nActive intents (carried over):"))
        for intent in briefing["active_intents"]:
            print(f"  {ui.dim('[' + intent['id'][:8] + ']')} {intent['statement']}")

    if briefing["toc_unlisted"]:
        print(ui.yellow(
            "\nFiles missing from toc.toml (reading order falls back to "
            "alphabetical for them): " + ", ".join(briefing["toc_unlisted"])
        ))
        print(ui.dim("  → add them to toc.toml in their true reading position."))

    if briefing["focus_areas"]:
        areas = briefing["focus_areas"]
        print(ui.bold(f"\nSuggested focus areas (declared but unrealized concepts):"))
        for area in areas[:8]:
            related = "; ".join(
                f"{r['name']} ({r['relation']})" for r in area["related"][:4]
            )
            extra = ui.dim(f" — related: {related}") if related else ""
            print(f"  • Introduce '{ui.bold(area['node']['name'])}'{extra}")
        if len(areas) > 8:
            print(ui.dim(f"  … and {len(areas) - 8} more."))


def cmd_briefing(args):
    db = _open_db(args)
    manuscript = _manuscript(db, args)
    _print_briefing(db, manuscript)


def _intent_preview(db: Database, manuscript: dict, statement: str) -> None:
    """Deterministic, zero-token feedback right after declaration: matched
    concepts with their state, or a fuzzy 'did you mean' when nothing
    matches. Never blocks the declaration (§9.2 — it is already recorded)."""
    import difflib
    import re as _re

    from .analysis import find_precedents

    mid = manuscript["id"]
    nodes = [dict(n) for n in db.all(
        "SELECT * FROM concept_nodes WHERE manuscript_id = ? AND status != 'retired'",
        (mid,),
    )]
    if not nodes:
        return
    matched = [n for n in nodes
               if any(terms.concept_pattern(nm).search(statement)
                      for nm in cg.node_names(n))]
    if not matched:
        names = [n["name"] for n in nodes]
        lower_map = {n.lower(): n for n in names}
        suggestions = []
        for word in _re.findall(r"[A-Za-z][A-Za-z-]{3,}", statement):
            for hit in difflib.get_close_matches(word.lower(), list(lower_map), n=1, cutoff=0.7):
                if lower_map[hit] not in suggestions:
                    suggestions.append(lower_map[hit])
        warning = "Note: this intent names no concept in the graph — guidance will offer only standing findings."
        if suggestions:
            warning += " Did you mean: " + ", ".join(f"'{s}'" for s in suggestions[:3]) + "?"
        print(ui.yellow(warning))
        return
    print(ui.bold("Preview:"))
    for node in matched[:5]:
        if node["status"] == "realized":
            print(f"  • {node['name']} — realized (in {node['introduced_in']})")
        else:
            neighbors = db.all(
                "SELECT * FROM concept_edges WHERE manuscript_id = ? "
                "AND status NOT IN ('rejected', 'retired') AND relation != 'co_occurs' "
                "AND (from_node = ? OR to_node = ?)",
                (mid, node["id"], node["id"]),
            )
            precedents = find_precedents(db, mid, node["id"], limit=1)
            extras = [f"{len(neighbors)} relationship(s)"]
            if precedents:
                extras.append(f"precedent available ({precedents[0]['label']})")
            print(f"  • {node['name']} — not yet written ({', '.join(extras)})")
    print(ui.dim("  → 'guide' for full suggestions with drafts."))


def _toc_openers(manuscript: dict) -> set:
    """Files that have essays beneath them in toc.toml — the ones a scope
    can name to mean a whole part. Best-effort: a missing or unparseable
    toc degrades to 'no openers', never raises."""
    from .revisions import read_manuscript_files
    from .structure import _toc_chapters, TOC_FILENAME

    try:
        files = read_manuscript_files(Path(manuscript["path"]))
    except OSError:
        return set()
    return {c["parent"] for c in _toc_chapters(files.get(TOC_FILENAME) or "")
            if c.get("parent")}


def _scope_sentence(scope: str | None) -> str:
    """What the scope MEANS, in words, at the moment the author sets it —
    an absent scope has a consequence now and they should see it once."""
    if scope:
        return (f"Scope {scope} — every rewrite of that essay (and of any "
                f"essay beneath it) serves this goal.")
    return ("Scope: the whole book — EVERY writeup, on every essay, will "
            "carry this goal. Place it instead with "
            "'intent scope <id> --scope <file>'.")


def _print_intent_set(result: dict, label: str) -> None:
    """The writeup's member set, grouped by tier, primary marked. One
    shape, printed by start, plan, intents and status."""
    view = result.get("intents_view") or []
    if not view:
        return
    block = result.get("intents") or {}
    state = (block.get("state") or "proposed").upper()
    tail = (" (frozen when you ratify the plan)" if state == "PROPOSED"
            else "")
    print(f"{label} — {len(view)}, {state}{tail}:")
    for member in view:
        scope = f"   ({member['scope']})" if member.get("scope") else ""
        mark = "  ← primary" if member.get("role") == "primary" else ""
        print(f"  {member['tier']:<11} [{member['id'][:8]}] "
              f"{member['statement']}{scope}{mark}")
    if block.get("tied"):
        print(ui.yellow(
            "  Two or more file-scoped intents are equally specific. The "
            "primary owns this writeup's episode: every beat verdict and "
            "every transition is recorded against it, and the others are "
            "cross-referenced at completion. Name it:"))
        print(ui.yellow(f"    write intents --primary "
                        f"{block['tied'][0][:11]}"))
    for member_id, entry in (block.get("deferred") or {}).items():
        print(ui.dim(f"  deferred [{member_id[:8]}] — \"{entry['reason']}\""))


def _print_newly_in_scope(result: dict) -> None:
    """The drift line, worded for the state the set is actually in.

    "newly in scope since RATIFICATION" is only true once there has been
    a ratification. Before the plan there has not been one, and the same
    words would tell the author their set was frozen when `--remove` is
    still open to them and nothing has been settled — the sentence would
    be describing the wrong half of the lifecycle."""
    frozen = (result.get("intents") or {}).get("state") == "frozen"
    heading = ("  newly in scope since ratification:" if frozen
               else "  in scope, but not on this writeup:")
    tail = (" (re-bills the cached prefix once)" if frozen else "")
    for member in result.get("newly_in_scope") or []:
        print(ui.yellow(heading))
        print(f"    [{member['id'][:8]}] {member['statement']}")
        print(ui.dim(
            f"    It has NOT joined. Join it: write intents --add "
            f"{member['id'][:11]}{tail} · "
            f"dismiss it: write intents --ignore {member['id'][:11]}"))
    for member in result.get("stale_members") or []:
        print(ui.dim(f"  note: member [{member['id'][:8]}] is now "
                     f"{member['status']} — the writeup still served it."))


def _print_intent_dispositions(dispositions: list) -> None:
    if not dispositions:
        return
    print("Intents:")
    unserved = False
    for entry in dispositions:
        role = "  (primary)" if entry.get("role") == "primary" else ""
        word = entry["disposition"]
        line = (f"  {word.upper() if word != 'served' else word:<9} "
                f"[{entry['id'][:8]}] {entry['statement']}{role}")
        if word == "served":
            print(line)
        else:
            print(ui.yellow(line))
        if word == "deferred":
            print(f"            — \"{entry.get('reason')}\"")
        if word == "unserved":
            unserved = True
            print(ui.yellow(
                f"            No accepted beat serves it and no deferral "
                f"was recorded. Either it was served (close it: intent "
                f"complete {entry['id'][:11]}) or it was not (write intents "
                f"--defer {entry['id'][:11]} --reason \"<why>\")."))
    if unserved:
        print(ui.yellow("            Completing anyway — the completion is "
                        "yours to make."))
    print(ui.dim("Recorded on each intent: served by this writeup."))


def _print_scope_triage(db, manuscript, prefix) -> None:
    """The one-time sitting's read (design-intent-scope §4). Evidence
    only — no ruling is made here, and no model is called."""
    rows = api.scope_evidence(db, manuscript, prefix or None)
    tally = api.scope_tally(db, manuscript)
    # The middle number is the whole point of the sitting: it is the one
    # the author cannot get any other way, and it only exists because a
    # book-wide RULING is distinguishable from a never-placed default.
    summary = (f"{tally['no_place']} with no place · "
               f"{tally['ruled_book_wide']} ruled book-wide · "
               f"{tally['scoped']} essay/chapter-scoped")
    if not rows:
        print(f"Nothing left to place — {summary}.")
        print(ui.dim("The middle number is the one that matters: those are "
                     "the goals every future writeup will carry, because "
                     "you decided they should."))
        return
    print(ui.bold(f"{len(rows)} active intent(s) with no place. Every one of "
                  f"them attaches to EVERY writeup until it has one."))
    print(ui.dim(f"  {summary}"))
    for row in rows:
        print()
        print(ui.bold(f"[{row['id'][:8]}] {row['statement']}"))
        print(ui.dim(f"  declared {row['created_at'][:10]}"
                     + (f" · {row['source']}" if row["source"] else "")))
        if row["files"]:
            print("  changes landed in: " + ", ".join(
                f"{f['file']} ({f['transitions']})" for f in row["files"][:6]))
        else:
            print(ui.dim("  no recorded changes hang off it"))
        for writeup in row["writeups"]:
            print(ui.dim(f"  writeup [{writeup['id'][:8]}] on "
                         f"{writeup['file']} ({writeup['status']})"))
        suggested = row["suggested"]
        where = (f"--scope {suggested['scope']}" if suggested["tier"] == "file"
                 else f"--chapter {suggested['scope']}"
                 if suggested["tier"] == "chapter" else "--book-wide")
        print(f"  suggested: {suggested['tier']} — {suggested['why']}")
        print(ui.dim(f"    intent scope {row['id'][:11]} {where}"))
    print()
    print(ui.dim(f"{summary}."))
    print(ui.dim("Rule each one from the evidence, not from memory. An "
                 "intent you cannot place is left alone and comes back next "
                 "sitting; one you rule book-wide is settled and will not "
                 "be offered again."))


def cmd_intent(args):
    db = _open_db(args)
    manuscript = _manuscript(db, args)
    if args.action == "show":
        if not args.statement:
            sys.exit("usage: authorlm intent show <id-prefix>")
        rows = [dict(r) for r in db.all(
            "SELECT * FROM declared_intents WHERE manuscript_id = ?",
            (manuscript["id"],)) if args.statement in r["id"]]
        if not rows:
            sys.exit(f"error: no intent matching '{args.statement}'.")
        for row in rows:
            print(ui.bold(f"[{row['id']}] {row['statement']}"))
            print(ui.dim(f"  {row['status']}"
                         + (f" · scope {row['scope']}" if row["scope"] else "")
                         + f" · declared {row['created_at'][:19]}"))
            if row["outcome"]:
                print(f"  outcome: {row['outcome']}")
            meta = loads(row.get("metadata"), {}) or {}
            crit = meta.get("critique") or {}
            if crit:
                print(ui.dim(f"  from critique: {crit.get('unit', '?')} "
                             f"#{crit.get('ordinal', '?')}"))
            threads = db.all(
                "SELECT * FROM doc_threads WHERE manuscript_id = ? "
                "AND json_extract(metadata, '$.intent_id') = ? LIMIT 6",
                (manuscript["id"], row["id"]))
            if threads:
                print(f"  {len(threads)} staged edit(s) serve this intent")
            ev = db.all(
                "SELECT * FROM evidence WHERE manuscript_id = ? "
                "AND target LIKE ? ORDER BY created_at DESC LIMIT 5",
                (manuscript["id"], f"%{row['statement'][:40]}%"))
            for e in ev:
                print(ui.dim(f"    [{e['evidence_type']}/{e['signal']}] "
                             f"{e['target'][:100]}"))
        return

    if args.action == "declare":
        scope = None
        if args.scope or args.chapter or args.manuscript_wide:
            try:
                scope = api._scope_target(manuscript, args.scope,
                                          args.chapter, args.manuscript_wide)
            except (ValueError, LookupError) as err:
                sys.exit(f"error: {err}")
        # `args.manuscript_wide` is the author saying "the whole book",
        # which is not the same act as saying nothing at all. Only the
        # explicit flag records a ruling.
        result = api.declare_intent(db, manuscript, args.statement,
                                    scope=scope,
                                    book_wide=bool(args.manuscript_wide))
        row = result["intent"]
        print(f"Declared intent [{row['id'][:8]}]: {args.statement}")
        print(ui.dim("  " + _scope_sentence(row["scope"])))
        _intent_preview(db, manuscript, args.statement)
        if not ses.active_session(db, manuscript["id"]):
            print("note: no active session — the intent is recorded but no episode was opened.")
    elif args.action == "scope":
        if args.triage:
            _print_scope_triage(db, manuscript, args.statement)
            return
        if not args.statement:
            sys.exit("usage: intent scope <id-prefix> --scope FILE | "
                     "--chapter OPENER | --book-wide  (or --triage)")
        try:
            result = api.scope_intent(db, manuscript, args.statement,
                                      scope=args.scope, chapter=args.chapter,
                                      manuscript_wide=args.manuscript_wide)
        except (ValueError, LookupError) as err:
            sys.exit(f"error: {err}")
        row = result["intent"]
        print(f"Scoped [{row['id'][:8]}]: {row['statement']}")
        print(ui.dim("  " + _scope_sentence(result["scope"])))
        for held in result["frozen_in"]:
            print(ui.dim(
                f"  writeup [{held['writeup'][:11]}] on {held['file']} "
                f"ratified this intent as [{held['tier']}] and is "
                f"UNAFFECTED — a re-scope routes future work, it never "
                f"rewrites what was already ratified."))
    elif args.action == "complete":
        intent = _find_by_prefix(db, "declared_intents", args.id, manuscript["id"])
        if intent["status"] != "active":
            sys.exit(f"error: intent is already {intent['status']}.")
        held = api._writeups_holding(db, manuscript, intent["id"])
        ses.complete_intent(db, intent, args.outcome)
        print(f"Intent completed: {intent['statement']}")
        for entry in held:
            print(ui.yellow(
                f"  note: writeup [{entry['writeup'][:11]}] on "
                f"{entry['file']} ratified this intent and is still open — "
                f"'write status' will now report it as a stale member."))
        if args.outcome:
            print(f"Outcome: {args.outcome}")
        _analyze_closed_episodes(db, manuscript, args)
    elif args.action == "abandon":
        intent = _find_by_prefix(db, "declared_intents", args.id, manuscript["id"])
        if intent["status"] != "active":
            sys.exit(f"error: intent is already {intent['status']}.")
        ses.abandon_intent(db, intent, args.outcome)
        print(f"Intent abandoned: {intent['statement']}")
        print(ui.dim("The declaration stays in history; it no longer drives guidance."))
    else:  # list
        rows = db.all(
            "SELECT * FROM declared_intents WHERE manuscript_id = ? ORDER BY created_at",
            (manuscript["id"],),
        )
        if not rows:
            print("No declared intents.")
        openers = _toc_openers(manuscript)
        for row in rows:
            outcome = f" → {row['outcome']}" if row["outcome"] else ""
            # The tier, not just the column: a scope naming a part opener
            # covers every essay beneath it, and that is the whole
            # difference between "this essay" and "this part".
            if not row["scope"]:
                # "book-wide" alone reads the same for a goal the author
                # deliberately made book-wide and one nobody has placed
                # yet, and they are opposite states.
                where = ("book-wide (ruled)" if api._scope_ruled(dict(row))
                         else "book-wide (default)")
            elif row["scope"] in openers:
                where = f"chapter {row['scope']}"
            else:
                where = f"file {row['scope']}"
            print(f"[{row['id'][:8]}] ({row['status']} · {where}) "
                  f"{row['statement']}{outcome}")


def cmd_critique(args):
    db = _open_db(args)
    manuscript = _manuscript(db, args)
    mid = manuscript["id"]
    if args.action == "import":
        if not args.target:
            sys.exit("usage: critique import <manifest.json>")
        manifest = json.loads(Path(args.target).read_text())
        result = crit.import_manifest(db, mid, manifest)
        print(f"Imported {result['intents']} intent(s) and "
              f"{result['style_laws']} style element(s) as proposed "
              f"({result['skipped']} already present, skipped).")
        for dup in result.get("duplicates", []):
            print(ui.dim(
                f"duplicate: {dup['unit']} #{dup['ordinal']} restates "
                f"{dup['existing_id']} ({dup['status']}, from "
                f"'{dup['source']}') — skipped, verdict stands"))
        for err in result["errors"]:
            print(ui.yellow(f"warning: {err}"))
        if result["intents"] or result["style_laws"]:
            print(ui.dim("Nothing is law yet — triage with 'critique triage' "
                         "(the global sitting first, then per-essay)."))
    elif args.action == "status":
        rows = crit.status(db, mid)
        if not rows:
            print("No critique material imported.")
        for r in rows:
            i, e = r["intents"], r["elements"]
            print(f"{r['name']}:")
            print(f"  intents:  {i['proposed']} proposed | "
                  f"{i['accepted']} accepted | {i['rejected']} rejected")
            print(f"  elements: {e['proposed']} proposed | "
                  f"{e['accepted']} accepted | {e['rejected']} rejected")
        _critique_pass_status(db, manuscript)
    elif args.action == "show":
        _critique_show(db, mid, args)
    elif args.action == "reason":
        _critique_reason(db, mid, args)
    elif args.action == "reopen":
        _critique_reopen(db, mid, args)
    elif args.action == "run":
        _critique_run(db, manuscript, args)
    elif args.action == "edits":
        _critique_edits_list(db, manuscript, args)
    elif args.action == "write":
        _critique_write(db, manuscript, args)
    elif args.action == "resolve":
        _critique_resolve_essay(db, manuscript, args)
    elif args.action == "rollback":
        _critique_rollback(db, manuscript, args)
    elif args.action == "list":
        if args.decided:
            return _critique_decided(db, manuscript, args)
        queue = _critique_queue(db, mid, args.scope)
        if not queue:
            print("No proposed critique items"
                  + (f" scoped to {args.scope}." if args.scope else "."))
            return
        for n, (kind, item) in enumerate(queue, 1):
            print(f"{ui.cyan(f'{n}.')} {_critique_item_line(kind, item)}")
        print(ui.dim("\nBulk verdicts by number (same --scope!) or id prefix: "
                     "critique triage --accept 1 2 5 | --reject 3 4 "
                     "--reason \"…\" | --revise 6 --text \"…\""))
    else:  # triage
        if args.edits:
            _critique_edits_triage(db, manuscript, args)
        else:
            _critique_triage(db, manuscript, args)


# ------------------------------------------------ settled-item verbs

def _critique_settled(db: Database, mid: str, token: str) -> tuple[str, dict]:
    """Any critique item, settled or not, by id prefix."""
    for kind, table in (("intent", "declared_intents"),
                        ("element", "style_laws")):
        rows = db.all(
            f"SELECT * FROM {table} WHERE manuscript_id = ? AND id LIKE ? "
            f"AND {crit.FROM_CRITIC}", (mid, f"%{token}%"))
        if len(rows) == 1:
            return kind, dict(rows[0])
        if len(rows) > 1:
            sys.exit(f"error: '{token}' is ambiguous ({len(rows)} matches).")
    sys.exit(f"error: no critique item matching '{token}'.")


def _critique_show(db: Database, mid: str, args) -> None:
    """A settled item's status, verdict, and reason — the 'what did I
    decide?' question, without SQL."""
    if not (args.target or args.query):
        sys.exit("usage: critique show <id-prefix> | critique show --query TEXT")
    if args.query:
        q = args.query.lower()
        rows = []
        for table, kind in (("declared_intents", "intent"),
                            ("style_laws", "element")):
            for r in db.all(f"SELECT * FROM {table} WHERE manuscript_id = ? "
                            f"AND {crit.FROM_CRITIC}", (mid,)):
                if q in r["statement"].lower():
                    rows.append((kind, dict(r)))
        if not rows:
            print(f"No critique items match '{args.query}'.")
        for kind, item in rows:
            _, reason, _ = crit.verdict_of(kind, item)
            status = {"proposed": ui.dim, "active": ui.green,
                      "rejected": ui.yellow}.get(item["status"], str)(
                          item["status"])
            print(f"{_critique_label(kind, item)} {status}")
            print(ui.wrap(item["statement"], indent="  "))
            if reason:
                print(ui.dim(ui.wrap("reason: " + reason, indent="  ")))
        return
    kind, item = _critique_settled(db, mid, args.target)
    print(_critique_label(kind, item))
    print(ui.wrap(item["statement"], indent="  "))
    color = {"proposed": ui.dim, "active": ui.green, "completed": ui.green,
             "rejected": ui.yellow}.get(item["status"], str)
    print("  status: " + color(item["status"]))
    _, reason, original = crit.verdict_of(kind, item)
    if reason:
        print("  reason: " + reason)
    if original:
        print(ui.dim(ui.wrap("critic wrote: " + original, indent="  ")))


def _critique_decided(db: Database, manuscript: dict, args) -> None:
    """`critique list --decided` — every settled item with its verdict and
    the author's reason. The point is that nobody has to open sqlite to
    remember what was already answered, or why."""
    rows = crit.decided(db, manuscript["id"], scope=args.scope,
                        verdict=args.verdict, query=args.query,
                        manuscript=manuscript)
    if not rows:
        print("No decided critique items"
              + (f" scoped to {args.scope}" if args.scope else "")
              + (f" with verdict '{args.verdict}'" if args.verdict else "")
              + (f" matching '{args.query}'" if args.query else "") + ".")
        return
    counts = crit.tally(rows)
    print(ui.bold(f"{len(rows)} decided") + ui.dim(
        " (" + ", ".join(f"{n} {v}" for v, n in sorted(counts.items())) + ")"))
    for d in rows:
        item, verdict = d["item"], d["verdict"]
        color = {"accept": ui.green, "revise": ui.cyan,
                 "reject": ui.yellow}.get(verdict, ui.dim)
        print()
        print(f"{_critique_label(d['kind'], item)} {color(verdict)}")
        print(ui.wrap(item["statement"], indent="  "))
        if d["reason"]:
            print(ui.dim(ui.wrap("reason: " + d["reason"], indent="  ")))
        if d["revised_from"]:
            print(ui.dim(ui.wrap("critic wrote: " + d["revised_from"],
                                 indent="  ")))
    print(ui.dim("\nAmend a reason: critique reason <id> --text \"…\"  |  "
                 "send one back to proposed: critique reopen <id>"))


def _critique_reason(db: Database, mid: str, args) -> None:
    """Amend a resolved item's recorded reason (stray keystrokes and
    wholesale markers happen; the evidence stream must be correctable)."""
    if not (args.target and args.text):
        sys.exit('usage: critique reason <id-prefix> --text "the real why"')
    kind, item = _critique_settled(db, mid, args.target)
    if item["status"] != "rejected":
        sys.exit(f"error: only rejected items carry a reason (this one is "
                 f"{item['status']}).")
    if kind == "intent":
        db.update("declared_intents", item["id"], {"outcome": args.text})
    else:
        meta = loads(item["metadata"], {})
        meta["rejection_reason"] = args.text
        db.update("style_laws", item["id"],
                  {"metadata": json.dumps(meta)})
    ev = ko_fields("ev")
    ev.update(manuscript_id=mid, episode_id=None,
              evidence_type="critique_triage", signal="reason_amended",
              target=f"{item['statement'][:120]} — {args.text}"[:200],
              supports_belief=None, weight="high")
    db.insert("evidence", ev)
    print(ui.green("reason amended") + f" [{item['id'][:8]}]")


def _critique_reopen(db: Database, mid: str, args) -> None:
    """Send a resolved item back to proposed."""
    if not args.target:
        sys.exit("usage: critique reopen <id-prefix>")
    kind, item = _critique_settled(db, mid, args.target)
    table = "declared_intents" if kind == "intent" else "style_laws"
    db.update(table, item["id"], {"status": "proposed"})
    print(ui.cyan("reopened") + f" [{item['id'][:8]}] — proposed again")


# --------------------------------------------------- the edit pass

def _critique_pass_row(db: Database, manuscript: dict):
    from . import passes

    p = passes.active_pass(db, manuscript["id"])
    if not p:
        # The pass belongs to the (single) imported critique source.
        srcs = db.all("SELECT id FROM sources WHERE kind = 'critic'")
        src = srcs[0]["id"] if srcs else db.source("system")
        p = passes.ensure_pass(db, manuscript["id"], src)
    return p


def _critique_pass_status(db: Database, manuscript: dict) -> None:
    from . import passes

    st = passes.status(db, manuscript)
    if not st["pass"]:
        print(ui.dim("No edit pass yet — 'critique run <essay>' starts one."))
        return
    print(ui.bold("Edit pass") + ui.dim(f"  cursor → {st['cursor_file']}"))
    colors = {"pending": ui.dim, "proposed": ui.cyan, "triaged": ui.cyan,
              "written": ui.yellow, "resolved": ui.green, "skipped": ui.dim}
    for row in st["essays"]:
        counts = " ".join(f"{k}:{v}" for k, v in row["threads"].items())
        marker = "▶" if row["at_cursor"] else " "
        print(f"  {marker} {row['file']:<22} "
              f"{colors[row['state']](row['state'])}"
              + (ui.dim(f"  {counts}") if counts else ""))


def _critique_run(db: Database, manuscript: dict, args) -> None:
    from . import passes

    if not args.target:
        sys.exit("usage: critique run <essay.md> [--force]")
    file = args.target
    p = _critique_pass_row(db, manuscript)
    config = _load_config(args)
    try:
        # The summaries the pass reads are rebuilt on use (ruling 3), each
        # level on its own model, each printing its cost line (ruling 9).
        from . import summaries as sums
        ctx = passes.build_context(db, manuscript, file, p, force=args.force,
                                   llm=sums.clients(config))
    except (RuntimeError, LookupError) as err:
        sys.exit(f"error: {err}")
    if ctx["forced"]:
        print(ui.yellow("--force: running WITHOUT the unconfirmed items "
                        "(they are not in the pass)."))
    # critique run prints no drafting context, so the in-flight warning
    # that rides inside it for the write path needs its own line here.
    if ctx.get("inflight"):
        names = ", ".join(ctx["inflight"])
        plural = ("essays in this pass's book context are"
                  if len(ctx["inflight"]) > 1
                  else "essay in this pass's book context is")
        print(ui.yellow(
            f"!! {len(ctx['inflight'])} {plural} being written right now, "
            f"in another\n!! writeup: {names}. The BEFORE/AFTER summary you "
            "are editing against is\n!! the PRE-REWRITE essay, taken from "
            "that writeup's pinned source version.\n!! Slightly suboptimal: "
            "this pass cannot see what that rewrite is doing."))
    llm = passes.editor_llm(config)
    if not llm.enabled:
        sys.exit("error: the LLM is disabled ([llm] enabled = false).")
    print(ui.dim(f"editor model: {llm.model} — {len(ctx['paragraphs'])} "
                 f"paragraphs, {len(ctx['intents'])} intent(s), "
                 f"{len(ctx['beliefs'])} belief(s), "
                 f"{len(ctx['before'])} before / {len(ctx['after'])} after "
                 "summaries"))
    try:
        result = passes.run_editor(llm, ctx)
    except (passes.ContractError, RuntimeError) as err:
        sys.exit(f"error: {err}")
    out = passes.stage(db, manuscript, p, file, result)
    n_rep = sum(1 for t in out["staged"] if t["proposed_old"])
    n_ins = len(out["staged"]) - n_rep
    print(ui.green(f"staged {n_rep} replacement(s) and {n_ins} insertion(s)")
          + ui.dim(f"; {len(out['suggestions'])} suggestion(s) filed as "
                   "proposed intents"))
    line = llm.stats_line()
    if line:
        print(ui.dim(line))
    print(ui.dim(f"Next: critique edits {file}  |  critique triage --edits "
                 f"{file}"))


def _edit_threads(db: Database, manuscript: dict, file: str) -> list[dict]:
    from . import passes
    return passes.staged_threads(db, manuscript["id"], file)


def _render_edit(n: int, t: dict, total: int) -> None:
    """One staged edit: id/state header, red-struck old, green new, why."""
    meta = loads(t.get("metadata"), {}) or {}
    kind = meta.get("kind", "replace")
    anchor = meta.get("anchor_paragraph")
    state = {"proposed": ui.dim, "accepted": ui.green,
             "rejected": ui.yellow}.get(t["state"], str)(t["state"])
    where = (f"after ¶{anchor}" if kind == "insert" else f"¶{anchor}")
    print(f"{ui.cyan(f'{n}.')} {ui.dim('[' + t['id'][:8] + ']')} {ui.bold(where)} "
          f"{ui.dim(kind)}  {state}"
          + (ui.dim(f"  → {meta['intent_id'][:11]}") if meta.get("intent_id")
             else ""))
    if t["proposed_old"]:
        print(ui.red_strike(ui.wrap(t["proposed_old"], indent="    ")))
    print(ui.green(ui.wrap(t["proposed_new"], indent="    ")))
    if t["note"]:
        print(ui.dim(ui.wrap("why: " + t["note"], indent="    ")))


def _critique_edits_list(db: Database, manuscript: dict, args) -> None:
    if not args.target:
        sys.exit("usage: critique edits <essay.md>")
    threads = _edit_threads(db, manuscript, args.target)
    if not threads:
        print(f"No staged edits for {args.target} — 'critique run "
              f"{args.target}' proposes some.")
        return
    for n, t in enumerate(threads, 1):
        _render_edit(n, t, len(threads))
        print()
    print(ui.dim("Verdicts: critique triage --edits <essay> [--accept N… "
                 "--reject N… --reason … --revise N --text … --undo N…]"))


def _critique_edits_triage(db: Database, manuscript: dict, args) -> None:
    from . import passes

    file = args.edits
    mid = manuscript["id"]
    p = _critique_pass_row(db, manuscript)
    threads = _edit_threads(db, manuscript, file)
    if not threads:
        print(f"No staged edits for {file}.")
        return

    def resolve(token: str) -> dict:
        if token.isdigit():
            n = int(token)
            if not 1 <= n <= len(threads):
                sys.exit(f"error: no edit {n} (there are {len(threads)}).")
            return threads[n - 1]
        hits = [t for t in threads if token in t["id"]]
        if len(hits) != 1:
            sys.exit(f"error: '{token}' matches {len(hits)} edits.")
        return hits[0]

    if args.accept or args.reject or args.revise or args.undo:
        if args.reject and not args.reason:
            sys.exit("error: --reject requires --reason (verbatim evidence).")
        for tok in args.accept or []:
            passes.verdict(db, mid, resolve(tok), "accept")
            print(ui.green(f"accepted {tok}"))
        for tok in args.reject or []:
            passes.verdict(db, mid, resolve(tok), "reject", args.reason)
            print(ui.yellow(f"rejected {tok}"))
        if args.revise:
            if not args.text:
                sys.exit("error: --revise requires --text.")
            passes.verdict(db, mid, resolve(args.revise), "revise", args.text)
            print(ui.green(f"revised & accepted {args.revise}"))
        for tok in args.undo or []:
            passes.verdict(db, mid, resolve(tok), "undo")
            print(ui.cyan(f"undone {tok} → proposed"))
        passes.mark_triaged(db, p, file)
        return

    print(ui.bold(f"{len(threads)} staged edit(s) for {file}.") + "  " + ui.dim(
        "[k]eep/accept  [r]eject (asks why)  [e]dit+accept  [u]ndo  "
        "[s]kip  [x] quit"))
    for n, t in enumerate(threads, 1):
        print()
        _render_edit(n, t, len(threads))
        while True:
            try:
                choice = input("  k/r/e/u/s/x> ").strip().lower()
            except (EOFError, KeyboardInterrupt):
                print()
                choice = "x"
            if choice in ("k", "r", "e", "u", "s", "x", "q"):
                break
            if choice == "a":
                print(ui.dim("  ? 'k' accepts here"))
        if choice in ("x", "q"):
            break
        if choice == "s":
            continue
        try:
            if choice == "k":
                passes.verdict(db, mid, t, "accept")
                print(ui.green("  accepted"))
            elif choice == "u":
                passes.verdict(db, mid, t, "undo")
                print(ui.cyan("  undone → proposed"))
            elif choice == "r":
                reason = ui.input_text(ui.dim("  why (verbatim)> ")).strip()
                passes.verdict(db, mid, t, "reject", reason or None)
                print(ui.yellow("  rejected"))
            elif choice == "e":
                new = ui.input_text(ui.dim("  your wording> ")).strip()
                if not new:
                    print(ui.dim("  no text — skipped"))
                    continue
                passes.verdict(db, mid, t, "revise", new)
                print(ui.green("  revised & accepted") + ui.dim(
                    " (the diff is evidence)"))
        except (EOFError, KeyboardInterrupt):
            print()
            break
        except ValueError as err:
            print(ui.yellow(f"  {err}"))
    passes.mark_triaged(db, p, file)
    left = sum(1 for t in _edit_threads(db, manuscript, file)
               if t["state"] == "proposed")
    print(ui.dim(f"\n{left} still undecided. Next: critique write {file} "
                 "(accepted edits → Doc as pending forms)."))


def _critique_write(db: Database, manuscript: dict, args) -> None:
    """Diff-write: accepted edits → the essay's Doc tab as pending forms.
    Pins the pre-pass version. Local keeps OLD.

    The checkout gate matches `filter push` (RISK-4): accepted edits were
    staged against local, and `write_pending_forms` opens with a levelling
    push that would overwrite Doc-side prose edits if the file is
    checked out. Refuse and name `doc pull` — never a silent wipe."""
    from . import gdocs, passes

    if not args.target:
        sys.exit("usage: critique write <essay.md>")
    file = args.target
    mid = manuscript["id"]
    p = _critique_pass_row(db, manuscript)
    threads = _edit_threads(db, manuscript, file)
    accepted = [t for t in threads if t["state"] == "accepted"]
    if not accepted:
        sys.exit(f"error: no accepted edits for {file} — triage first.")
    # Before pin / OAuth / Doc writes: staging read `old` from local.
    try:
        api._checkout_gate(db, manuscript, file)
    except ValueError as err:
        sys.exit(f"error: {err}")
    # Pristine check + pin: the pass row remembers what to roll back to.
    from .revisions import collect_revision
    version = collect_revision(db, manuscript, session_id=None,
                               source="critique-pin")
    if version is None:
        version = _revisions.latest_version(db, mid)
    if version:
        passes.pin_version(db, p, file, version["id"])
    config = _load_config(args)
    try:
        service = gdocs.get_service(config, args.workspace, interactive=True)
        docs_service = gdocs.get_docs_service(config, args.workspace,
                                              interactive=True)
    except ValueError as err:
        sys.exit(f"error: {err}")
    # Compose locally first — this is where a drifted paragraph fails
    # loudly, before any Doc write. `accepted`, not `threads`: compose
    # and the surgical writer both honour every thread they are given
    # (no state filter), and the critique pass's contract is unchanged
    # — accepted edits only — stated HERE, where it belongs.
    text = (Path(manuscript["path"]) / file).read_text(encoding="utf-8")
    try:
        passes.compose_marked_text(text, accepted)
    except ValueError as err:
        sys.exit(f"error: {err}")
    result = gdocs.write_pending_forms(db, manuscript, file, accepted,
                                       service, docs_service)
    for t in result["written"]:
        db.update("doc_threads", t["id"], {"state": "written"})
    for t, why in result["failed"]:
        print(ui.yellow(f"  could not write [{t['id'][:8]}]: {why}"))
    if result["written"]:
        passes.set_essay_state(db, p, file, "written")
    print(ui.green(f"wrote {len(result['written'])} pending form(s)")
          + ui.dim(f" to {result['url']}"))
    print(ui.dim("Read and post-edit the {{new}} halves in the Doc; then "
                 f"'critique resolve {file}' makes them final. Local keeps "
                 "the old text until then."))


def _critique_resolve_essay(db: Database, manuscript: dict, args) -> None:
    """The confirmation gate (design §6.3 step 5). Explicit only."""
    from . import gdocs, passes, summaries as sums

    if not args.target:
        sys.exit("usage: critique resolve <essay.md>")
    file = args.target
    mid = manuscript["id"]
    p = _critique_pass_row(db, manuscript)
    written = passes.staged_threads(db, mid, file, states=("written",))
    if not written:
        sys.exit(f"error: nothing written to the Doc for {file} — "
                 "'critique write' first (or nothing to resolve).")
    config = _load_config(args)
    try:
        service = gdocs.get_service(config, args.workspace, interactive=True)
        docs_service = gdocs.get_docs_service(config, args.workspace,
                                              interactive=True)
    except ValueError as err:
        sys.exit(f"error: {err}")
    # Read the tab as MARKDOWN (the same export + order-aware
    # split_tabbed_export path 'doc pull' uses) instead of the textRun
    # walk critique_tab_text used — textRuns carry no heading/list/bold/
    # link markup, which is what flattened every essay to plain prose
    # (it-x7-1). Three-wayed against local so an edit made elsewhere in
    # the tab still lands, and a genuine two-sided edit is surfaced
    # instead of a side being picked silently.
    fetched = gdocs.tab_marked_markdown(db, manuscript, file,
                                          service, docs_service)
    if fetched["state"] == "missing":
        sys.exit(f"error: '{file}' has no matching section in the "
                 "master Doc export — 'doc push' first")
    if fetched["state"] == "conflict":
        sys.exit(f"error: '{file}' changed both locally and in the Doc "
                 "since the last sync — resolve refuses to guess which "
                 "wins. Compare the local file against the Doc tab by "
                 "hand, then re-run 'critique resolve'.")
    for warn in fetched["marker_warnings"]:
        print(ui.yellow(f"  {warn}"))
    marked = fetched["marked"]
    final, forms = passes.final_text_from_marked(marked, written=written)
    # Snapshot whatever is on disk right now — including any local edit
    # made outside this Doc/critique flow — before it's overwritten below
    # (BUG-2 / A1).
    with contextlib.redirect_stdout(io.StringIO()):
        api.collect(db, manuscript, config, source="pre-critique-resolve")
    # Apply locally: the author's post-edits win. The Doc never carries
    # illustration embed lines (push strips them), so write-back must
    # re-insert them — the same `_write_resolved_text` path filter/lens
    # resolve use. Writing the tab text as-is silently unlinked every
    # rendered plate while leaving the [Illustration:] tag (SMSTTD,
    # 2026-09-02; critique was missed when that writer was shared).
    path = Path(manuscript["path"]) / file
    gdocs._write_resolved_text(path, Path(manuscript["path"]), final)
    diffs = passes.record_resolution(db, mid, file, forms, final_text=final)
    # No push: the author settles these forms in the Doc themselves, in
    # most cases. The Doc keeps them until their next ordinary 'doc push'.
    print(ui.green(f"resolved {file}: {len(forms)} form(s) made final")
          + (ui.dim(f", {len(diffs)} modified acceptance(s) recorded")
             if diffs else ""))
    for d in diffs:
        print(ui.dim(f"  «{clamp(d['proposal'])}» → "
                     f"«{clamp(d['final'])}»"))
    # Collect, then rebuild this essay's summary at the gate.
    #
    # NO_EPISODE, not ambient (AQ; §15.17's disposition table, the
    # critique-resolve row). `episode=None` means "the session's most
    # recently created open episode, whatever goal it belongs to", so
    # this collect used to file the resolve's transitions against
    # whichever intent happened to be open — making a completion report
    # say a substantive goal was served by an edit sweep. Settling
    # staged edits is hygiene, not goal-work: the version history, the
    # `critique_edit` evidence rows and the pass row are the complete
    # record. The pre-resolve collect above stays AMBIENT, deliberately:
    # it snapshots the author's own uncollected local edits, which
    # predate this verb, exactly as `write_start`'s first collect does.
    with contextlib.redirect_stdout(io.StringIO()):
        api.collect(db, manuscript, config, source="critique-resolve",
                    episode=api.NO_EPISODE)
    llms = sums.clients(config)
    if llms["essay"].enabled:
        try:
            new_row = sums.rebuild_one(db, manuscript, file, llms,
                                       echo=lambda line: print(ui.dim(line)))
            print(ui.dim("summary rebuilt; downstream marked upstream_stale"))
            _print_coverage_note(file, new_row.get("coverage"))
        except Exception as err:  # noqa: BLE001
            print(ui.yellow(f"summary rebuild failed ({err}) — run "
                            f"'summarize rebuild {file}'"))
    passes.set_essay_state(db, p, file, "resolved")
    order = [f for f, _ in sums.units(manuscript)]
    if file in order:
        idx = order.index(file)
        if idx >= p["cursor"]:
            db.update("critique_passes", p["id"], {"cursor": idx + 1})
    _print_pattern_candidate(
        passes.settle_learnings(db, manuscript, diffs, config))
    nxt = order[idx + 1] if file in order and idx + 1 < len(order) else None
    print(ui.dim(f"Next essay: {nxt} — 'critique run {nxt}' when you say so."
                 if nxt else "That was the last essay in reading order."))


def _print_pattern_candidate(candidate: dict | None) -> None:
    """The one line a resolve's pattern candidate earns. The distiller
    itself is `passes.settle_learnings`, shared by both passes and both
    filter transports; each CLI path owns its own output."""
    if candidate:
        print(ui.yellow("Pattern candidate from your post-edits: "
                        + ui.shorten(candidate.get("statement", ""), 70)))


def _critique_rollback(db: Database, manuscript: dict, args) -> None:
    """Restore the pinned pre-pass state for one essay: local file from
    the pinned version, Doc tab re-pushed clean; verdicts stay as
    evidence; threads → withdrawn."""
    from . import gdocs, passes

    if not args.target:
        sys.exit("usage: critique rollback <essay.md>")
    file = args.target
    mid = manuscript["id"]
    p = _critique_pass_row(db, manuscript)
    pin = passes.pinned_version(p, file)
    if not pin:
        sys.exit(f"error: no pinned version for {file} — nothing was written.")
    if not _revisions.version_by_id(db, pin):
        sys.exit("error: pinned version is missing from the record.")
    # Under whichever name the essay had when the version was pinned.
    pinned_text = _revisions._version_text(db, pin, file)
    if pinned_text is None:
        sys.exit(f"error: pinned version has no {file}.")
    # Snapshot the current disk state before it's overwritten below — an
    # uncollected local edit made since the pin must not be silently
    # destroyed by the rollback (BUG-2 / A1). Config is loaded here,
    # above the write, so the pre-collect can run.
    config = _load_config(args)
    with contextlib.redirect_stdout(io.StringIO()):
        api.collect(db, manuscript, config, source="pre-critique-rollback")
    (Path(manuscript["path"]) / file).write_text(pinned_text, encoding="utf-8")
    for t in passes.staged_threads(db, mid, file,
                                   states=("written", "accepted", "proposed",
                                           "rejected")):
        db.update("doc_threads", t["id"], {"state": "withdrawn"})
    # The restore itself, recorded — and filed under NO episode (AQ;
    # §15.17's disposition table). Two things were wrong here. The
    # rollback was never collected at all, so the version history had the
    # pre-rollback snapshot and then a gap where the restore should be;
    # and had it been collected ambiently it would have filed the
    # UNWINDING of an edit pass against whatever goal happened to be
    # open, which is the same lie `critique resolve` was telling one
    # function away. `filter rollback` does exactly this, and the two
    # verbs now agree.
    #
    # The pre-rollback collect above stays AMBIENT, deliberately: it
    # snapshots the author's own uncollected edit, which is their work
    # and predates this verb.
    with contextlib.redirect_stdout(io.StringIO()):
        api.collect(db, manuscript, config, source="critique-rollback",
                    episode=api.NO_EPISODE)
    try:
        service = gdocs.get_service(config, args.workspace, interactive=True)
        docs_service = gdocs.get_docs_service(config, args.workspace,
                                              interactive=True)
        gdocs.push_doc(db, manuscript, file, service=service,
                       docs_service=docs_service)
        print(ui.dim("Doc tab restored."))
    except ValueError as err:
        print(ui.yellow(f"local restored; Doc not reachable ({err}) — "
                        f"'doc push {file}' when it is."))
    passes.set_essay_state(db, p, file, "pending")
    print(ui.green(f"rolled back {file}") + ui.dim(
        " — verdicts kept as evidence; re-run when ready."))


def _critique_label(kind: str, item: dict) -> str:
    """The colored identity row: cyan id, dim provenance label."""
    meta = loads(item["metadata"], {}).get("critique", {})
    where = item.get("scope") or item.get("file") or (
        "guide" if item.get("guide_id") else "manuscript")
    label = f"{meta.get('unit', '?')} #{meta.get('ordinal', '?')}"
    return (ui.cyan(f"[{item['id'][:8]}]")
            + ui.dim(f" ({label} | {where} | {kind})"))


def _critique_item_line(kind: str, item: dict) -> str:
    return f"{_critique_label(kind, item)} {item['statement']}"


def _critique_resolve(db: Database, mid: str, prefix: str) -> tuple[str, dict]:
    for kind, table in (("intent", "declared_intents"),
                        ("element", "style_laws")):
        rows = db.all(
            f"SELECT * FROM {table} WHERE manuscript_id = ? "
            "AND status = 'proposed' AND id LIKE ?",
            (mid, f"%{prefix}%"))
        if len(rows) == 1:
            return kind, dict(rows[0])
        if len(rows) > 1:
            sys.exit(f"error: '{prefix}' is ambiguous ({len(rows)} matches).")
    sys.exit(f"error: no proposed critique item matching '{prefix}'.")


def _critique_verdict(db: Database, mid: str, kind: str, item: dict,
                      verdict: str, text: str | None = None) -> None:
    fns = {
        ("intent", "accept"): crit.accept_intent,
        ("intent", "reject"): crit.reject_intent,
        ("intent", "revise"): crit.revise_intent,
        ("element", "accept"): crit.accept_element,
        ("element", "reject"): crit.reject_element,
        ("element", "revise"): crit.revise_element,
    }
    fn = fns[(kind, verdict)]
    if verdict == "accept":
        fn(db, mid, item)
    else:
        fn(db, mid, item, text)


def _critique_queue(db: Database, mid: str,
                    scope: str | None) -> list[tuple[str, dict]]:
    return crit.queue(db, mid, scope)


def _critique_triage(db: Database, manuscript: dict, args) -> None:
    mid = manuscript["id"]
    if args.accept or args.reject or args.revise:
        if args.reject and not args.reason:
            sys.exit("error: --reject requires --reason (the author's "
                     "words are the evidence).")
        if args.revise and not args.text:
            sys.exit("error: --revise requires --text (the author's "
                     "replacement wording).")
        # One snapshot for every number in this invocation: verdicts must
        # not renumber the queue out from under later tokens.
        queue = _critique_queue(db, mid, args.scope)

        def resolve(token: str) -> tuple[str, dict]:
            if token.isdigit():
                n = int(token)
                if not 1 <= n <= len(queue):
                    sys.exit(f"error: no item {n} — the pending list has "
                             f"{len(queue)} item(s) (did the --scope match "
                             "your 'critique list' run?).")
                return queue[n - 1]
            return _critique_resolve(db, mid, token)

        for token in args.accept or []:
            kind, item = resolve(token)
            _critique_verdict(db, mid, kind, item, "accept")
            print(ui.green(f"accepted [{item['id'][:8]}]")
                  + f" {item['statement'][:70]}")
        for token in args.reject or []:
            kind, item = resolve(token)
            _critique_verdict(db, mid, kind, item, "reject", args.reason)
            print(ui.yellow(f"rejected [{item['id'][:8]}]")
                  + f" {item['statement'][:70]}")
        if args.revise:
            kind, item = resolve(args.revise)
            _critique_verdict(db, mid, kind, item, "revise", args.text)
            print(ui.green(f"revised & accepted [{item['id'][:8]}]")
                  + ui.dim(" (provenance is now yours)"))
        return
    queue = _critique_queue(db, mid, args.scope)
    if not queue:
        print("Nothing to triage.")
        return
    # Keys match the concept/illustration loops: k = keep/accept ('a' is
    # reserved for 'alias' in concept triage — same finger, same meaning
    # everywhere), x/q both quit.
    print(ui.bold(f"{len(queue)} proposed item(s).") + "  " + ui.dim(
        "[k]eep/accept  [r]eject (asks why)  [e]dit+accept  [s]kip  "
        "[x] quit"))
    verdicts = 0
    for kind, item in queue:
        print()
        print(_critique_label(kind, item))
        print(ui.wrap(item["statement"], indent="  "))
        try:
            while True:
                # Plain prompt: ANSI codes inside an input() prompt make
                # readline miscount the line and overwrite on wrap.
                choice = input("  k/r/e/s/x> ").strip().lower()
                if choice in ("k", "r", "e", "s", "q", "x"):
                    break
                if choice == "a":
                    print(ui.dim("  ? 'k' accepts here (concept triage "
                                 "reserves 'a' for alias)"))
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if choice in ("q", "x"):
            break
        if choice == "s":
            continue
        if choice == "r":
            try:
                reason = ui.input_text(
                    ui.dim("  why (verbatim, required)> ")).strip()
            except (EOFError, KeyboardInterrupt):
                print()
                break
            if not reason:
                print(ui.dim("  no reason given — skipped instead."))
                continue
            _critique_verdict(db, mid, kind, item, "reject", reason)
            print(ui.yellow("  rejected") + ui.dim(" (reason kept verbatim)"))
        elif choice == "e":
            try:
                new_text = ui.input_text(ui.dim("  your wording> ")).strip()
            except (EOFError, KeyboardInterrupt):
                print()
                break
            if not new_text:
                print(ui.dim("  no text given — skipped instead."))
                continue
            _critique_verdict(db, mid, kind, item, "revise", new_text)
            print(ui.green("  revised & accepted")
                  + ui.dim(" (provenance is now yours; critic's original "
                           "kept as lineage)"))
        else:
            _critique_verdict(db, mid, kind, item, "accept")
            print(ui.green("  accepted"))
        verdicts += 1
    pend = crit.pending(db, mid, scope=args.scope)
    remaining = len(pend["intents"]) + len(pend["elements"])
    print(f"\n{verdicts} verdict(s) recorded; {remaining} still proposed.")


def _print_coverage_note(file: str, cov: dict | None) -> None:
    """Report (never silently) when a rebuilt essay summary's MOVES did
    not cite every section with a body, cited one the essay lacks, or
    its FLOW skipped a heading — the structural check of summary-
    hierarchy design §3.4, verified, not just requested."""
    if not cov or cov["complete"]:
        return
    parts = []
    if cov.get("missing"):
        parts.append(f"section(s) {cov['missing']} not cited in MOVES")
    if cov.get("unknown"):
        parts.append(f"cited section(s) {cov['unknown']} the essay lacks")
    if cov.get("flow_missing"):
        parts.append("FLOW skips " + ", ".join(
            f"'{h}'" for h in cov["flow_missing"]))
    print(ui.yellow(f"  {file}: section coverage incomplete — "
                    + "; ".join(parts)))


def _summarize_unit_text(db, manuscript: dict, file: str) -> str:
    from . import summaries as sums

    texts, _unlisted, _flight = sums.capture(db, manuscript)
    if file not in texts:
        sys.exit(f"error: '{file}' is not a unit of the manuscript.")
    return texts[file]


def _summarize_show(args, db, manuscript: dict) -> None:
    """`summarize show <file> [--section N] [--paragraph N] [--json]`
    (summary-hierarchy design §8): the essay block; one section's block
    with its paragraph gists; one paragraph's record."""
    from . import summaries as sums

    text = _summarize_unit_text(db, manuscript, args.file)
    verse = args.file in sums.verse_files_of(manuscript)
    secs = sums.sections_of(text, verse_file=verse)
    if args.paragraph is not None:
        para = next((p for s in secs for p in s["paragraphs"]
                     if p["ordinal"] == args.paragraph), None)
        if para is None:
            sys.exit(f"error: {args.file} has no paragraph {args.paragraph} "
                     f"(it has {sum(len(s['paragraphs']) for s in secs)}).")
        row = sums._current_paragraph_rows(db, manuscript["id"], args.file
                                           ).get(para["para_hash"])
        rec = {"file": args.file, "ordinal": para["ordinal"],
               "section_ordinal": para["section_ordinal"],
               "kind": para["kind"], "para_hash": para["para_hash"],
               "text": para["text"],
               "record": sums._record_of(row) if row else None,
               "model": row["model"] if row else None}
        if args.json:
            print(json.dumps(rec, indent=2, ensure_ascii=False))
            return
        print(ui.bold(f"{args.file} ¶{para['ordinal']}")
              + ui.dim(f"  ({para['kind']}, §{para['section_ordinal']})"))
        print(ui.dim(para["text"]))
        if rec["record"] is None:
            print(ui.yellow("  no current record — run 'summarize rebuild "
                            f"{args.file} --level paragraph'."))
            return
        print(json.dumps(rec["record"], indent=2, ensure_ascii=False))
        return
    if args.section is not None:
        sec = next((s for s in secs if s["section_ordinal"] == args.section),
                   None)
        if sec is None:
            sys.exit(f"error: {args.file} has no section {args.section} "
                     f"(it has {len(secs)}).")
        row = sums._current_section_rows(db, manuscript["id"], args.file
                                         ).get(sec["section_hash"])
        records = sums._current_paragraph_rows(db, manuscript["id"], args.file)
        gists = [{"ordinal": p["ordinal"], "kind": p["kind"],
                  "gist": (sums._record_of(records[p["para_hash"]])["gist"]
                           if p["para_hash"] in records else None)}
                 for p in sec["paragraphs"] if p["kind"] != "heading"]
        out = {"file": args.file, "section_ordinal": sec["section_ordinal"],
               "heading": sec["heading"], "section_hash": sec["section_hash"],
               "summary": row["summary"] if row else None,
               "model": row["model"] if row else None, "paragraphs": gists}
        if args.json:
            print(json.dumps(out, indent=2, ensure_ascii=False))
            return
        print(ui.bold(f"{args.file} §{sec['section_ordinal']} "
                      f"{sec['heading'] or '(preamble)'}"))
        if row is None:
            print(ui.yellow("  no current summary — run 'summarize rebuild "
                            f"{args.file} --level section'."))
        else:
            print(row["summary"])
        print(ui.dim("paragraphs:"))
        for g in gists:
            print(f"  [{g['ordinal']}] " + (g["gist"] or ui.yellow("(no record)")))
        return
    row = db.one("SELECT * FROM essay_summaries WHERE manuscript_id = ? "
                 "AND file = ?", (manuscript["id"], args.file))
    if args.json:
        unit = sums.for_unit(db, manuscript, args.file, text=text)
        print(json.dumps(unit, indent=2, ensure_ascii=False, default=str))
        return
    if not row:
        sys.exit(f"no summary for {args.file} — run 'summarize rebuild'.")
    state = sums.level_status(db, manuscript, args.file, text,
                              verse_file=verse)["essay"]["state"]
    print(ui.bold(args.file) + ui.dim(f"  ({state}; {row['created_at'][:19]}Z"
                                      f"{', ' + row['model'] if row['model'] else ''})"))
    print(row["summary"])


def _devedit_arc(db, manuscript, folder, params, args):
    """`devedit arc …`: the arc step (devedit.py, "arcs")."""
    from . import devedit

    verb = params[0] if params else "status"
    try:
        if verb == "status":
            rows = devedit.arc_status(db, manuscript, folder)
            if args.json:
                print(json.dumps(rows, indent=1))
                return
            for r in rows:
                extra = f" ({r['outcome']})" if r.get("outcome") else ""
                print(f"  {r['state']:<12} {r['file']}{extra}")
            return
        file = params[1]
        if verb == "pack":
            print(devedit.arc_pack(db, manuscript, folder, file))
        elif verb == "show":
            print(json.dumps(devedit.arc_record(folder, file), ensure_ascii=False,
                             indent=1))
        elif verb == "propose":
            rec = devedit.arc_propose(folder, file, json.loads(sys.stdin.read()))
            print(ui.green(f"arc round {len(rec['rounds'])} recorded for {file} → "
                           f"{devedit.arc_path(folder, file)}"))
        elif verb == "answer":
            text = args.text if args.text else sys.stdin.read()
            devedit.arc_answer(folder, file, text, via="chat")
            print(ui.green(f"answer recorded for {file}"))
        elif verb == "settle":
            outcome = params[2]
            cand = int(params[3]) if len(params) > 3 else None
            arc = (json.loads(sys.stdin.read())
                   if outcome == "arc" and cand is None else None)
            rec = devedit.arc_settle(folder, manuscript, file, outcome,
                                     candidate=cand, arc=arc,
                                     reason=args.reason or "", via="chat")
            print(ui.green(f"{file}: arc settled ({outcome})"
                           + (" and approved in _profiles/examples.md"
                              if rec["settled"].get("arc") else "")))
        else:
            sys.exit(f"error: unknown arc verb '{verb}'")
    except (IndexError, LookupError, RuntimeError, ValueError,
            json.JSONDecodeError) as err:
        sys.exit(f"error: {err or 'usage: devedit arc status|pack|show|propose|answer|settle <file> …'}")


def cmd_devedit(args):
    """`authorlm devedit …`: the chat surface of a developmental edit run
    (devedit.py). The `developmental-editing` skill drives these verbs."""
    from . import devedit

    db = _open_db(args)
    manuscript = _manuscript(db, args)
    if args.action == "new":
        folder = devedit.new_run(manuscript)
        for path in devedit.state(folder).get("archived") or []:
            print(ui.dim(f"  archived an earlier run → {path}"))
        print(ui.green(f"Started run {folder.name} at {folder}"))
        args.action = "coverage"
    try:
        folder = devedit.run_dir(manuscript, args.run)
    except LookupError as err:
        sys.exit(f"error: {err}")
    params = args.params or []
    if args.action == "coverage":
        try:
            for name in args.edit or []:
                devedit.move_coverage(folder, name, "edit")
            for name in args.reference or []:
                devedit.move_coverage(folder, name, "reference")
        except (LookupError, RuntimeError, ValueError) as err:
            sys.exit(f"error: {err}")
        if args.lock:
            devedit.confirm_coverage(folder)
        cov = devedit.state(folder)["coverage"]
        print(ui.bold(f"Run {folder.name} covers") + ui.dim(
            f"  ({'confirmed ' + cov['confirmed'] if cov.get('confirmed') else 'NOT confirmed'})"))
        print("  edit:      " + ", ".join(cov["edit"]))
        print("  reference: " + ", ".join(cov["reference"]))
        if not cov.get("confirmed"):
            print(ui.dim("  confirm with 'authorlm devedit coverage --lock'"))
        return
    if args.action == "status":
        rows = devedit.status(folder, manuscript)
        if args.json:
            print(json.dumps(rows, indent=2))
            return
        print(ui.bold(f"Run {folder.name}") + ui.dim(f"  {folder}"))
        for r in rows:
            color = {"done": ui.green, "stale": ui.yellow,
                     "running": ui.cyan}.get(r["status"], ui.dim)
            who = " · ".join(x for x in (r.get("executor"), r.get("model"),
                                         r.get("effort")) if x)
            print(f"  {r['step']:<10} {color(r['status'])}"
                  + (ui.dim(f"  {who}") if who else "")
                  + (ui.yellow(f"  changed: {', '.join(r['changed'])}")
                     if r.get("changed") else ""))
        nxt = devedit.next_step(folder, manuscript)
        print(ui.dim(f"  next: {nxt or 'nothing — the run is complete'}"))
        return
    if args.action == "step":
        if len(params) != 2:
            sys.exit("usage: devedit step <step> <pending|running|done> "
                     "[--executor X] [--model M] [--effort E] [--note N]")
        try:
            entry = devedit.mark_step(folder, manuscript, params[0], params[1],
                                      executor=args.executor, model=args.model,
                                      effort=args.effort, note=args.note)
        except (ValueError, RuntimeError) as err:
            sys.exit(f"error: {err}")
        print(ui.green(f"{params[0]}: {entry['status']}"))
        return
    if args.action == "stage":
        try:
            if params[:1] == ["close"]:
                row = devedit.close_stage(folder, int(params[1]))
                print(ui.green(f"Stage {row['n']} ({row['name']}) closed"))
                return
            rows = devedit.stage_status(folder)
        except (IndexError, ValueError, RuntimeError, LookupError) as err:
            sys.exit(f"error: {err or 'usage: devedit stage [close <n>]'}")
        if args.json:
            print(json.dumps(rows, indent=2, ensure_ascii=False))
            return
        for r in rows:
            flag = (ui.green("closed") if r["closed"] else ui.yellow("open"))
            print(f"  {r['n']}. {r['name']:<28} {flag}  "
                  f"{len(r['finished'])}/{len(r['edit'])} essays finished · "
                  f"letter {'yes' if r['letter'] else 'no'} · "
                  f"decisions {r['answered']}/{r['decisions']}")
        return
    if args.action == "audit":
        problems = devedit.audit(db, manuscript, folder)
        for p_ in problems:
            print(ui.yellow(f"  {p_}"))
        print(ui.green("audit: nothing to fix") if not problems
              else ui.bold(f"audit: {len(problems)} to fix before the run"))
        return
    if args.action == "terms":
        try:
            rows = devedit.term_index(folder, manuscript)
        except RuntimeError as err:
            sys.exit(f"error: {err}")
        for r in rows:
            print(f"  {r['term']} ({r['count']}×): {', '.join(r['files'])}")
        print(ui.green(f"{len(rows)} terms from the finished essays"))
        return
    if args.action == "pack":
        try:
            text = (devedit.book_pack(db, manuscript, folder, args.stage) if args.book
                    else devedit.essay_pack(db, manuscript, folder, params[0],
                                            trial=args.trial))
        except (IndexError, LookupError, RuntimeError) as err:
            sys.exit(f"error: {err or 'usage: devedit pack <file> | --book'}")
        print(text)
        return
    if args.action == "arc":
        _devedit_arc(db, manuscript, folder, params, args)
        return
    if args.action == "note":
        text = args.text if args.text else sys.stdin.read()
        try:
            devedit.note(folder, params[0], text)
        except (IndexError, LookupError, ValueError) as err:
            sys.exit(f"error: {err or 'usage: devedit note <file> (entry on stdin or --text)'}")
        print(ui.green(f"notebook: {params[0]} finished → {folder / devedit.NOTEBOOK}"))
        return
    if args.action == "read":
        try:
            print(devedit.read(folder, manuscript, params[0], args.section,
                               via=args.via)
                  if params else devedit.sources_listing(folder, manuscript))
        except (IndexError, LookupError, RuntimeError) as err:
            sys.exit(f"error: {err or 'usage: devedit read <file> [--section N] [--via FILE]'}")
        return
    if args.action == "models":
        try:
            rows = devedit.agent_settings(_load_config(args))
        except ValueError as err:
            sys.exit(f"error: {err}")
        if args.json:
            print(json.dumps(rows, indent=2))
            return
        for step, row in rows.items():
            print(f"  {step:<10} " + (" · ".join(f"{k} {v}" for k, v in row.items())
                                      or ui.yellow("not set in [devedit]")))
        return
    if args.action in ("gather", "group", "build-queue"):
        fn = {"gather": devedit.gather, "group": devedit.group,
              "build-queue": devedit.build_queue}[args.action]
        try:
            rows = fn(db, folder)
        except (RuntimeError, ValueError) as err:
            sys.exit(f"error: {err}")
        where = {"gather": "items (database, devedit_items)",
                 "group": str(folder / "groups.json"),
                 "build-queue": "queue (database, devedit_items)"}[args.action]
        print(ui.green(f"{len(rows)} → {where}"))
        return
    if args.action == "import-record":
        try:
            out = devedit.import_record(db, folder)
        except (LookupError, ValueError) as err:
            sys.exit(f"error: {err}")
        print(ui.green(f"Imported run {folder.name}: {out['queued']} queued, "
                       f"{out['items']} gathered, {out['events']} event(s); "
                       f"{out['kept']} already in the database kept as they are"))
        print(ui.dim("  the files in the run folder are untouched"))
        return
    if args.action == "decisions":
        rows = devedit.decisions(folder, args.stage)
        if args.json:
            print(json.dumps(rows, indent=2, ensure_ascii=False))
            return
        for r in rows:
            answer = (f"{r['answer']} ({'binding' if r.get('binding', True) else 'provisional'})"
                      if r.get("answered") else ui.yellow("unanswered"))
            print(f"  {r['n']}. {r['question']}  → {answer}")
        return
    if args.action == "decide":
        if len(params) != 2:
            sys.exit("usage: devedit decide <n> <answer> [--reason R] [--provisional]")
        try:
            row = devedit.decide_and_apply(db, folder, manuscript, int(params[0]),
                                           params[1], args.reason or "",
                                           binding=not args.provisional,
                                           stage=args.stage)
            for a in row.get("applied") or []:
                print((ui.yellow(f"  not applied: {a['error']}") if a.get("error")
                       else ui.dim(f"  applied {a['id']} to {a['file']}")))
        except (LookupError, ValueError) as err:
            sys.exit(f"error: {err}")
        print(ui.green(f"Decision {row['n']}: {row['answer']}"))
        return
    if args.action == "next":
        rest = devedit.pending(db, folder)
        if not rest:
            print(ui.green("No items left."))
            return
        item = rest[0]
        if args.json:
            print(json.dumps(item, indent=2, ensure_ascii=False))
            return
        print(ui.bold(f"#{item['id']} · {item.get('tier', '')}")
              + ui.dim(f"  {len(rest)} left"))
        if item.get("original") is not None:
            print(devedit.markdown_diff(item["original"], item["proposed"]))
        else:
            print(item.get("move") or item.get("proposed") or "")
        print(ui.dim("Why: ") + devedit.why_of(item))
        if item.get("drift"):
            print(ui.yellow("Drift from the essay's summary: ") + item["drift"])
        return
    if args.action == "verdict":
        if len(params) != 2:
            sys.exit("usage: devedit verdict <id> accept|reject|defer "
                     "[--text T] [--reason R]")
        try:
            # An item already decided is revised: an accept is undone in
            # the file, or swapped for the new wording.
            done = any(i["id"] == params[0] and i.get("verdict")
                       for i in devedit.queue(db, folder))
            fn = devedit.revise if done else devedit.verdict
            item = fn(db, folder, manuscript, params[0], params[1],
                      text=args.text, reason=args.reason or "")
        except (LookupError, RuntimeError, ValueError) as err:
            sys.exit(f"error: {err}")
        print(ui.green(f"#{item['id']}: {item['verdict']}"
                       + (" (revised)" if item.get("revised") else "")))
        return
    sys.exit(f"error: unknown devedit action '{args.action}'")


def _summarize_outline(args, db, manuscript: dict) -> None:
    """`summarize outline <file>`: the FLOW paragraph and each section's
    POINT, the one-screen map (§8)."""
    from . import summaries as sums

    text = _summarize_unit_text(db, manuscript, args.file)
    verse = args.file in sums.verse_files_of(manuscript)
    row = db.one("SELECT summary FROM essay_summaries WHERE manuscript_id = ? "
                 "AND file = ?", (manuscript["id"], args.file))
    rows = sums._current_section_rows(db, manuscript["id"], args.file)
    print(ui.bold(args.file))
    flow = sums.flow_of(row["summary"]) if row else ""
    print(ui.cyan("FLOW: ") + (flow or ui.yellow(
        "(no essay summary — run 'summarize rebuild')")))
    for sec in sums.sections_of(text, verse_file=verse):
        srow = rows.get(sec["section_hash"])
        point = (sums.point_of(srow["summary"]) if srow
                 else ui.yellow("(no section summary)"))
        print(f"  [{sec['section_ordinal']}] "
              f"{ui.bold(sec['heading'] or '(preamble)')} — {point}")


def cmd_summarize(args):
    from . import summaries as sums

    db = _open_db(args)
    manuscript = _manuscript(db, args)
    if args.action == "status":
        if args.level:
            if args.level not in sums.LEVELS:
                sys.exit(f"error: --level must be one of "
                         f"{', '.join(sums.LEVELS)}.")
            for r in sums.hierarchy_status(db, manuscript):
                st = r[args.level]
                color = {"fresh": ui.green, "stale": ui.yellow,
                         "upstream_stale": ui.dim, "missing": ui.yellow,
                         "deprecated": ui.yellow, "rewriting": ui.cyan,
                         "unwritten": ui.cyan}.get(st["state"], ui.yellow)
                counts = (f"  {st['current']}/{st['needed']} row(s)"
                          if "needed" in st else
                          ("  sections moved" if st.get("sections_moved")
                           else ""))
                print(f"  {r['file']:<22} {color(st['state'])}{ui.dim(counts)}")
            return
        rows = sums.status(db, manuscript)
        counts: dict[str, int] = {}
        for r in rows:
            counts[r["state"]] = counts.get(r["state"], 0) + 1
            # cyan for the in-flight states: notable, but not "you must
            # act", which is what yellow means in this view.
            color = {"fresh": ui.green, "stale": ui.yellow,
                     "upstream_stale": ui.dim, "missing": ui.yellow,
                     "deprecated": ui.yellow, "rewriting": ui.cyan,
                     "unwritten": ui.cyan}.get(r["state"], ui.yellow)
            words = f"  {r['words']}w" if r["words"] else ""
            print(f"  {r['file']:<22} {color(r['state'])}{ui.dim(words)}")
        print(ui.dim("  " + ", ".join(f"{n} {s}" for s, n in counts.items())))
        return
    if args.action == "put":
        if not args.file or not args.section:
            sys.exit("usage: summarize put <file> --section N "
                     "(stdin: POINT / MOVES / DEPENDS ON / LEAVES OPEN)")
        texts, _unlisted, _flight = sums._context_units(db, manuscript)
        if args.file not in texts:
            sys.exit(f"error: '{args.file}' is not a unit of the manuscript")
        summary = _stdin_text()
        if not summary:
            sys.exit("put reads the section summary from stdin")
        try:
            row = sums.put_section_summary(db, manuscript, args.file,
                                           texts[args.file], args.section,
                                           summary)
        except ValueError as err:
            sys.exit(f"error: {err}")
        print(ui.green(f"Stored {args.file} §{args.section} "
                       f"({row['heading'] or 'preamble'}), fresh until the "
                       "section's text changes."))
        return
    if args.action in ("show", "outline"):
        if not args.file:
            sys.exit(f"usage: summarize {args.action} <file>")
        (_summarize_show if args.action == "show" else _summarize_outline)(
            args, db, manuscript)
        return
    # rebuild [file] [--level …] [--all]: the deliberate pass of
    # summary-hierarchy design §4.5 / §8. Each level that built anything
    # prints its own line with its cost (ruling 9). A named file's ESSAY
    # row is rebuilt whatever its state (the confirmation-gate shape), its
    # lower levels lazily first; with --level the named file is simply
    # the scope and only --all forces.
    level = args.level or "essay"
    if level not in sums.LEVELS:
        sys.exit(f"error: --level must be one of {', '.join(sums.LEVELS)}.")
    llms = sums.clients(_load_config(args), model=args.model,
                        effort=args.effort)
    if not llms[level].enabled:
        sys.exit("error: the LLM is disabled ([llm] enabled = false) — "
                 "summaries need it.")
    print(ui.dim("models: " + ", ".join(
        f"{lv} {c.model}" for lv, c in llms.items()
        if lv in sums.LEVELS[:sums.LEVELS.index(level) + 1])))
    try:
        report = sums.rebuild(
            db, manuscript, llms, level=level,
            files=[args.file] if args.file else None,
            force=args.all or (bool(args.file) and level == "essay"),
            echo=lambda line: print(ui.dim(line)),
            progress=lambda f: print(ui.dim(f"  {level} level: {f}…")))
    except LookupError as err:
        sys.exit(f"error: {err}")
    if level == "essay":
        if args.file and args.file in report["built"]:
            row = db.one("SELECT summary FROM essay_summaries WHERE "
                         "manuscript_id = ? AND file = ?",
                         (manuscript["id"], args.file))
            print(ui.green(f"rebuilt {args.file}") + ui.dim(
                f" ({len(row['summary'].split())} words); downstream "
                "summaries marked upstream_stale"))
        else:
            print(ui.green(f"built {len(report['built'])}") + ui.dim(
                " essay summar" + ("y" if len(report["built"]) == 1 else "ies")))
        for f, cov in report["misses"]:
            _print_coverage_note(f, cov)
        for f, why in report["skipped"]:
            print(ui.yellow(f"  skipped {f} — {why}"))
    else:
        print(ui.green(f"{level} level up to date over "
                       f"{len(report['files'])} file(s) touched"))
    for f, pinned in sums.inflight_sources(db, manuscript).items():
        if pinned is None and (not args.file or f == args.file):
            print(ui.cyan(
                f"  skipped {f} — a writeup is writing it for the first "
                "time, so there is no pre-rewrite text to summarize"))


def _print_board(args, board: dict, lines: list[str]) -> None:
    """A verb's board: the same facts as one JSON object under `--json`,
    else as the given lines followed by the `next` hint."""
    if getattr(args, "json", False):
        print(json.dumps(board, ensure_ascii=False, indent=2))
        return
    for line in lines:
        print(line)
    if board.get("next"):
        print(ui.dim(f"next: {board['next']}"))


def _register_entry_lines(entry: dict) -> list[str]:
    scope = "the whole book" if entry["scope"] is None else entry["scope"]
    lines = [f"{entry['kind']}/{entry['key']}  {entry['id']}  "
             f"{entry['status']}  ({scope})",
             f"  Author's words: {entry['author_words'] or '(none yet)'}",
             f"  Reading:        {entry['reading'] or '(none yet)'}"]
    if entry["test"]:
        lines.append(f"  Test:           {entry['test']}")
    if entry["supersedes"]:
        lines.append(f"  Supersedes:     {entry['supersedes']}")
    if entry["note"]:
        lines.append(f"  Note:           {entry['note']}")
    return lines


def _register_use_lines(uses: list[dict], heading: str) -> list[str]:
    if not uses:
        return [f"{heading}: none"]
    lines = [f"{heading}: {len(uses)}"]
    for use in uses:
        where = f"  in {use['document_id']}" if use["document_id"] else ""
        if use["step_run_id"]:
            where += f"  step {use['step']}, run {use['step_run_id']}"
        lines.append(f"  {use['mode']:<8} {use['actor']}{where}  "
                     f"{use['note']}")
    return lines


def cmd_register(args):
    """`authorlm register …`: the register of settled choices
    (register.py)."""
    from . import register

    db = _open_db(args)
    manuscript = _manuscript(db, args)
    name = manuscript["name"]
    try:
        if args.action == "add":
            entry = register.add(
                db, manuscript, args.kind, args.key,
                author_words=args.author_words or "",
                reading=args.reading or "", test=args.test, scope=args.scope)
            board = {"entry": entry,
                     "next": f"authorlm register settle {entry['kind']}/"
                             f"{entry['key']} -m {name}"}
            lines = ["Proposed (not settled):"] + _register_entry_lines(entry)
        elif args.action == "settle":
            entry = register.settle(
                db, manuscript, args.entry, author_words=args.author_words,
                reading=args.reading, test=args.test)
            board = {"entry": entry,
                     "next": "show the author this reading; if it is not "
                             "what they meant: authorlm register revise "
                             f"{entry['kind']}/{entry['key']} --reading '…' "
                             f"-m {name}"}
            lines = ["Settled:"] + _register_entry_lines(entry)
        elif args.action == "reopen":
            board = register.reopen(db, manuscript, args.entry, args.reason)
            board["next"] = (
                "settle it again as it stands (authorlm register settle), "
                "or change it (authorlm register revise)")
            lines = (["Reopened:"] + _register_entry_lines(board["entry"])
                     + _register_use_lines(
                         board["uses"], "Work that rested on it"))
        elif args.action == "revise":
            board = register.revise(
                db, manuscript, args.entry, author_words=args.author_words,
                reading=args.reading, test=args.test, reason=args.reason)
            entry = board["entry"]
            board["next"] = (
                f"authorlm register settle {entry['kind']}/{entry['key']} "
                f"-m {name}" if entry["status"] == "proposed" else
                "look again at the work listed, which rested on the old "
                "entry" if board["uses"] else
                f"authorlm register show {entry['id']} -m {name}")
            lines = ["Now:"] + _register_entry_lines(entry)
            if board["superseded"]:
                lines += ([f"Superseded (kept): {board['superseded']['id']}"]
                          + _register_use_lines(
                              board["uses"], "Work that rested on the old "
                                             "entry and needs a look"))
        elif args.action == "list":
            entries = register.list_entries(
                db, manuscript, kind=args.kind, status=args.status,
                include_superseded=args.superseded)
            counts: dict[str, int] = {}
            for entry in entries:
                counts[entry["status"]] = counts.get(entry["status"], 0) + 1
            board = {"entries": entries, "counts": counts,
                     "next": f"authorlm register show <kind/key> -m {name}"}
            lines = [f"{e['kind']}/{e['key']:<24} {e['status']:<10} "
                     f"{e['id']}" for e in entries] or [
                         "The register is empty."]
            lines.append(", ".join(f"{n} {s}" for s, n in counts.items()))
        elif args.action == "show":
            board = register.show(db, manuscript, args.entry)
            board["next"] = (
                "to change it: authorlm register revise "
                f"{board['entry']['id']} -m {name}")
            lines = _register_entry_lines(board["entry"])
            if board["superseded_by"]:
                lines.append(f"  Superseded by:  {board['superseded_by']}")
            lines += _register_use_lines(board["uses"], "Work resting on it")
        elif args.action == "use":
            use = register.use(
                db, manuscript, args.entry, mode=args.mode, actor=args.actor,
                note=args.note or "", step_run_id=args.step_run,
                document=args.document)
            board = {"use": use,
                     "next": f"authorlm register uses {use['entry_id']} "
                             f"-m {name}"}
            lines = _register_use_lines([use], "Recorded")
        else:
            uses = register.uses(db, manuscript, args.entry)
            board = {"uses": uses,
                     "next": f"authorlm register show {args.entry} "
                             f"-m {name}"}
            lines = _register_use_lines(uses, "Work resting on it")
    except (LookupError, ValueError) as err:
        sys.exit(f"error: {err}")
    _print_board(args, board, lines)


def _change_lines(change: dict) -> list[str]:
    """One change as an author reads it: the words before and after in
    full, and the reason."""
    state = ("" if change["status"] == "applied" else
             f"  PUT BACK by {change['reverted_by']}: "
             f"{change['reverted_reason']}")
    return [f"{change['id']}  {change['file']}  {change['role']} "
            f"({change['step']}, run {change['run']}){state}",
            f"  was:     «{change['old']}»",
            f"  became:  «{change['new']}»",
            f"  why:     {change['note']}",
            *([ui.yellow("  ! drops or re-capitalizes a term of the "
                         "book's vocabulary: " + ", ".join(
                             f"'{term}'" for term in lost))]
              if (lost := change.get("protected_lost")) else []), ""]


def _read_changes_json(source: str):
    text = (sys.stdin.read() if source == "-"
            else Path(source).read_text(encoding="utf-8"))
    try:
        return json.loads(text)
    except json.JSONDecodeError as err:
        raise ValueError(f"the changes are not valid JSON: {err}")


def _book_status_lines(board: dict) -> list[str]:
    lines = ["agent edits: " + (
        "direct (a step that changes text lands its changes in the "
        "chapter file; authorlm book changes lists them)"
        if board["agent_edits"] == "direct" else
        "forms (an agent's edit waits for the author)")]
    for wait in board["waiting_on"]:
        where = "" if wait["scope"] == "book" else f" ({wait['label']})"
        asked = "" if wait["asked"] else "  (not asked yet: start the step)"
        lines.append(f"waiting on {wait['who']}: {wait['step']}{where}"
                     f"{asked}")
    for step in board["steps"]:
        counts: dict[str, int] = {}
        for cell in step["scopes"]:
            counts[cell["state"]] = counts.get(cell["state"], 0) + 1
        summary = (", ".join(f"{n} {s}" for s, n in counts.items())
                   if step["grain"] != "book"
                   else step["scopes"][0]["state"]) or f"no {step['grain']} yet"
        lines.append(f"{step['id']:<24} {step['role']:<20} "
                     f"{step['actor']:<16} {step['grain']:<8} {summary}")
        for cell in step["scopes"]:
            moving = cell["state"] in ("ready", "running", "waiting")
            if (moving and step["grain"] != "book") \
                    or cell["rests_on_restarted"] or cell["contract_changed"]:
                flag = ("  rests on a step restarted since"
                        if cell["rests_on_restarted"] else "")
                if cell["contract_changed"]:
                    flag += ("  made under an earlier version of this "
                             "step's contract")
                run = f"  {cell['run']}" if cell["run"] else ""
                lines.append(f"    {cell['label']}: {cell['state']}{run}"
                             f"{flag}")
    lines += [ui.yellow(f"warning: {w}") for w in board["warnings"]]
    return lines


def _rule_list(values: list[str] | None) -> list[str] | None:
    """`--only a,b --only c` as [a, b, c]; None when the flag is absent."""
    if not values:
        return None
    return [name.strip() for value in values for name in value.split(",")
            if name.strip()]


def cmd_book(args):
    """`authorlm book …`: a book's workflow of roles (book.py). AuthorLM
    says what is next, hands out the pack and records the result; the
    conversation driving these verbs, or a person, does the step."""
    from . import book

    db = _open_db(args)
    manuscript = _manuscript(db, args)
    name = manuscript["name"]
    try:
        if args.action == "init":
            board = book.init_definition(db, manuscript,
                                         overwrite=args.overwrite)
            board["next"] = f"authorlm book next -m {name}"
            lines = [("Replaced the workflow definition with the default: "
                      if board["overwrote"] else
                      "Wrote the default workflow definition: ")
                     + board["path"]]
        elif args.action == "status":
            board = book.status(db, manuscript)
            lines = _book_status_lines(board)
        elif args.action == "next":
            board = book.next_runs(db, manuscript)
            lines = []
            for row in board["ready"]:
                who = (f"waiting on {row['waiting_on']}"
                       if row["waiting_on"] else "ready for an agent")
                lines.append(f"{row['step']} ({row['label']}): {who}  "
                             f"{row['command']}")
            for row in board["in_progress"]:
                who = (f"waiting on {row['waiting_on']}"
                       if row["waiting_on"] else "running")
                lines.append(f"{row['step']} ({row['label']}): {who}, "
                             f"run {row['run']}")
            lines = lines or ["Nothing is ready to start."]
        elif args.action == "start":
            board = book.start(db, manuscript, args.step, args.scope,
                               note=args.note or "")
            run = board["run"]
            state = (f"waiting on {board['waiting_on']}"
                     + (" (notified)" if board["notified"] else "")
                     if board["waiting_on"] else "running")
            lines = [f"Started {run['step']} ({run['scope_label']}), "
                     f"attempt {run['attempt']}: run {run['id']}, {state}"]
        elif args.action == "done":
            result = None
            if args.result_json:
                text = (sys.stdin.read() if args.result_json == "-"
                        else Path(args.result_json).read_text(
                            encoding="utf-8"))
                try:
                    result = json.loads(text)
                except json.JSONDecodeError as err:
                    raise ValueError(f"the result is not valid JSON: {err}")
            run = book.finish(db, manuscript, args.run_id, result)
            board = {"run": run, "next": f"authorlm book next -m {name}"}
            lines = [f"Done: {run['step']} ({run['scope_label']}), "
                     f"run {run['id']}"]
        elif args.action == "fail":
            run = book.fail(db, manuscript, args.run_id,
                            reason=args.reason or "")
            board = {"run": run, "next": f"authorlm book next -m {name}"}
            lines = [f"Failed: {run['step']} ({run['scope_label']}), "
                     f"run {run['id']}: {run['failed_reason']}"]
        elif args.action in ("land", "draft"):
            from . import changes

            config = _load_config(args)
            if args.action == "land":
                board = changes.land(
                    db, manuscript, config, args.run_id, args.file,
                    _read_changes_json(args.changes_json),
                    workspace=args.workspace)
                lines = [f"Landed {len(board['landed'])} change(s) in "
                         f"{board['file']} ({board['role']}, run "
                         f"{board['run']}):", ""]
                for change in board["landed"]:
                    lines += _change_lines(change)
                for warning in board["warnings"]:
                    lines += [ui.yellow(f"warning: {warning['message']}"),
                              ""]
            else:
                text = (sys.stdin.read() if args.text_file == "-"
                        else Path(args.text_file).read_text(encoding="utf-8"))
                board = changes.draft(db, manuscript, config, args.run_id,
                                      args.file, text,
                                      workspace=args.workspace)
                lines = [f"Drafted {board['file']}: {board['words']} words "
                         f"(run {board['run']})"
                         + (", written over the earlier draft, which is "
                            "kept in the snapshot before this one"
                            if board["replaced"] else "")]
        elif args.action == "changes":
            from . import changes

            board = changes.list_changes(
                db, manuscript, run=args.run, step=args.step,
                scope=args.scope, file=args.file, status=args.status,
                since=args.since)
            lines = []
            for change in board["changes"]:
                lines += _change_lines(change)
            counts = board["counts"]
            lines.append(f"{counts['applied']} applied, "
                         f"{counts['reverted']} put back"
                         if board["changes"] else "No change matches.")
        elif args.action == "revert":
            from . import changes

            board = changes.revert(
                db, manuscript, _load_config(args), args.change_ids,
                run=args.run, reason=args.reason or "", by=args.by,
                workspace=args.workspace)
            lines = []
            for change in board["reverted"]:
                lines += [f"Put back {change['id']} in {change['file']}:",
                          f"  «{change['new']}»",
                          f"  is again «{change['old']}»", ""]
            for item in board["declined"]:
                lines += [ui.yellow(f"Left as it is: {item['id']} in "
                                    f"{item['file']}: {item['why']}"), ""]
            _print_board(args, board, lines)
            if board["declined"]:
                sys.exit(1)
            return
        elif args.action == "lint":
            from . import changes

            only, skip = _rule_list(args.only), _rule_list(args.skip)
            if args.all == bool(args.file):
                raise ValueError(
                    "give one chapter file, or --all for the whole book: "
                    f"authorlm book lint --all -m {name}")
            fixed_lines: list[str] = []
            if args.fix:
                # §11.9 U9: lint's mechanical fixes are applied directly
                # and listed, before the report of what is left.
                from . import critic, gdocs as _gd

                if args.all:
                    _files, order = critic.book(manuscript)
                    targets = [n for n in order if n in _files]
                else:
                    targets = [args.file]
                config = _load_config(args)
                fixed = changes.lint_fix(
                    db, manuscript, targets, config=config,
                    only=only, skip=skip,
                    services=lambda: (
                        _gd.get_service(config, args.workspace,
                                        interactive=False),
                        _gd.get_docs_service(config, args.workspace,
                                             interactive=False)))
                for tab in fixed["tabs"]:
                    for change in tab.get("changes") or []:
                        fixed_lines += [f"fixed {tab['file']}:{change['line']}",
                                        f"  - {' '.join(change['before'].split())}",
                                        f"  + {' '.join(change['after'].split())}"]
                    for b in tab.get("blocked") or []:
                        fixed_lines.append(ui.yellow(
                            f"not fixed {tab['file']} ({b['id']}): "
                            f"{b['reason']}"))
                    if tab.get("message"):
                        fixed_lines.append(ui.dim(tab["message"]))
                fixed_lines.append(
                    f"lint --fix: {fixed['applied']} mechanical fix(es) "
                    f"applied, {fixed['blocked']} not"
                    if fixed["tabs"] else
                    "lint --fix: no quote mark, dash or link to fix")
                fixed_lines.append("")
            if args.all:
                board = changes.lint_book(db, manuscript, only=only,
                                          skip=skip)
                lines = []
                for finding in board["findings"]:
                    place = finding["file"] + (
                        f":{finding['line']}" if finding.get("line") else "")
                    lines += [f"{place}  [{finding['severity']}] "
                              f"{finding['code']}: {finding['message']}",
                              f"  «{finding['quote']}»"]
                if lines:
                    lines.append("")
                if board.get("variant_words"):
                    words = board["variant_words"]
                    lines.append(
                        f"spelling: the manuscript is set to "
                        f"{'British' if board['variant'] == 'uk' else 'American'}"
                        f"; it holds {words['us']} American-only and "
                        f"{words['uk']} British-only spellings")
                lines.append(f"{board['files']} files: " + (", ".join(
                    f"{n} {rule}" for rule, n in board["rules"].items())
                    or "clean"))
            else:
                board = changes.lint_chapter(db, manuscript, args.file,
                                             only=only, skip=skip)
                lines = []
                for finding in board["findings"]:
                    lines += [f"[{finding['severity']}] {finding['code']}: "
                              f"{finding['message']}",
                              ("  the paragraph that opens «"
                               if finding["code"] == "reading-grade"
                               else f"  line {finding['line']} «"
                               if finding.get("line") else "  «")
                              + f"{finding['quote']}»", ""]
                counts = board["counts"]
                lines.append(f"{board['file']}: " + (", ".join(
                    f"{counts[name]} {name}" for name in ("error", "warning",
                                                          "info")
                    if counts.get(name)) or "clean"))
                if board["rules"]:
                    lines.append("by rule: " + ", ".join(
                        f"{n} {rule}" for rule, n in board["rules"].items()))
            if args.fix:
                board["fixed"] = fixed
                lines = fixed_lines + lines
        elif args.action == "lint-accept":
            from . import changes

            board = changes.lint_accept(db, manuscript, args.words,
                                        dry_run=args.dry_run)
            verb = "Would add" if board["dry_run"] else "Added"
            lines = []
            if board["added"]:
                lines.append(f"{verb} to {board['path']}: "
                             + ", ".join(board["added"]))
            if board["already"]:
                lines.append("Already accepted: "
                             + ", ".join(board["already"]))
        elif args.action == "history":
            board = book.history(db, manuscript, scope=args.scope,
                                 step=args.step)
            lines = [f"{e['at'][:19]}  {e['step']} ({e['scope_label']})  "
                     + (f"{e['to_status']} (noted)"
                        if e["from_status"] == e["to_status"] else
                        f"{e['from_status'] or 'started'} → "
                        f"{e['to_status']}")
                     + f"  {e['run']}  {e['actor']}"
                     + (f"  {e['reason']}" if e["reason"] else "")
                     for e in board["events"]] or ["No step has run yet."]
        elif args.action == "diagram":
            board = book.diagram(db, manuscript, args.scope)
            if not args.json:
                print(board["mermaid"], end="")
                return
            lines = []
        elif args.action == "restart":
            board = book.restart(db, manuscript, args.step, args.scope,
                                 reason=args.reason or "",
                                 dry_run=args.dry_run)
            runs = board["superseded"]
            lines = [("would supersede " if board["dry_run"]
                      else "superseded ") + f"{len(runs)} run(s), each kept "
                     "with its result:"]
            lines += [f"  {run['id']}  {run['step']} ({run['scope_label']}), "
                      f"attempt {run['attempt']}" for run in runs]
            if board["landed"]:
                total = sum(item["applied"] for item in board["landed"])
                lines += ["", ui.yellow(
                    f"{total} change(s) these runs landed are still in the "
                    "chapter files. A restart puts nothing back; to put a "
                    "run's changes back:")]
                lines += [f"  {item['step']} ({item['scope_label']}), "
                          f"{item['applied']} applied:  {item['revert']}"
                          for item in board["landed"]]
        elif args.action == "assign":
            board = book.assign(db, manuscript, args.step, args.actor)
            board["next"] = f"authorlm book status -m {name}"
            lines = [f"{board['step']}: {board['was']} → {board['actor']} "
                     f"({board['path']}); runs already started keep "
                     "their actor"]
        else:
            board = book.show_run(db, manuscript, args.run_id)
            run = board["run"]
            board["next"] = f"authorlm book status -m {name}"
            lines = [f"{run['id']}  {run['step']} ({run['scope_label']}), "
                     f"attempt {run['attempt']}: {run['status']}, "
                     f"{run['actor']}",
                     f"  pack: {board['pack_path']}",
                     f"  result keys: {', '.join(run['result']) or 'none'} "
                     "(--json prints the result)",
                     f"  register uses recorded: {len(board['uses'])}"]
            if run["superseded_reason"]:
                lines.append(f"  superseded: {run['superseded_reason']}")
    except OSError as err:
        sys.exit(f"error: {err}")
    except (LookupError, ValueError) as err:
        sys.exit(f"error: {err}")
    _print_board(args, board, lines)


def _add_register_parser(sub, common) -> None:
    """`authorlm register <verb>`: one leaf parser per verb."""
    p = sub.add_parser(
        "register",
        help="the register of settled choices: the author's words and the "
             "machine's reading of them, and the work that rests on each")
    verbs = p.add_subparsers(dest="action", required=True)

    def leaf(name: str, text: str, example: str):
        parser = verbs.add_parser(
            name, parents=[common], help=text, description=text,
            epilog=f"example: {example}")
        parser.add_argument("--json", action="store_true",
                            help="print the board as one JSON object")
        parser.set_defaults(func=cmd_register)
        return parser

    def words(parser, verb: str) -> None:
        parser.add_argument("--author-words", dest="author_words",
                            help=f"{verb}: the author's words, verbatim")
        parser.add_argument("--reading",
                            help=f"{verb}: the machine's reading of those "
                                 "words, one to three sentences")
        parser.add_argument("--test",
                            help=f"{verb}: the entry restated as a check a "
                                 "chapter meets or fails")

    from .register import KINDS as kinds
    from .register import MODES as modes

    q = leaf("add", "propose an entry; it is settled only by 'settle'",
             "authorlm register add reader newcomer --author-words "
             "'Someone who has never meditated.' --reading 'The reader is "
             "new to the practice.'")
    q.add_argument("kind", choices=kinds, help="the kind of choice")
    q.add_argument("key", help="a short slug naming the entry, e.g. "
                               "chapter-one")
    words(q, "add")
    q.add_argument("--scope", help="the chapter the choice is about (file "
                                   "name or dc- id; default: the whole book)")
    q = leaf("settle", "settle an entry, showing the author's words and "
                       "the reading side by side; needs both",
             "authorlm register settle reader/newcomer")
    q.add_argument("entry", help="the entry: kind/key or its id")
    words(q, "settle a proposed entry")
    q = leaf("reopen", "mark a settled entry reopened and list the work "
                       "that rested on it",
             "authorlm register reopen reader/newcomer --reason 'the "
             "author wants experts too'")
    q.add_argument("entry", help="the entry: kind/key or its id")
    q.add_argument("--reason", help="why it is reopened")
    q = leaf("revise", "change an entry's words or reading: a new entry "
                       "supersedes the old one, which is kept, and the "
                       "work that rested on the old one is listed",
             "authorlm register revise reader/newcomer --reading 'A "
             "newcomer; no length limit.'")
    q.add_argument("entry", help="the entry: kind/key or its id")
    words(q, "revise")
    q.add_argument("--reason", help="why it changed")
    q = leaf("list", "the register's entries by kind, with a count per "
                     "status", "authorlm register list --kind thesis")
    q.add_argument("--kind", choices=kinds, help="only this kind")
    q.add_argument("--status", choices=["proposed", "settled", "reopened",
                                        "superseded"],
                   help="only this status")
    q.add_argument("--superseded", action="store_true",
                   help="include superseded entries")
    q = leaf("show", "one entry: the author's words and the reading side "
                     "by side, and every use labelled applies or infers",
             "authorlm register show reader/newcomer")
    q.add_argument("entry", help="the entry: kind/key or its id")
    q = leaf("use", "record that a piece of work rests on a settled entry, "
                    "and whether it applies the entry or infers from it",
             "authorlm register use reader/newcomer --mode infers --actor "
             "agent:drafter --document one.md --note 'left the Pali terms "
             "out'")
    q.add_argument("entry", help="the entry: kind/key or its id")
    q.add_argument("--mode", required=True, choices=modes,
                   help="applies: the work does what the entry says; "
                        "infers: the work goes beyond what it says")
    q.add_argument("--actor", required=True,
                   help="who did the work, e.g. agent:drafter or "
                        "human:author")
    q.add_argument("--note", help="what rests on the entry, in a line")
    q.add_argument("--document", help="the chapter the work is in (file "
                                      "name or dc- id)")
    q.add_argument("--step-run", dest="step_run",
                   help="the book workflow run that did the work (sr- id)")
    q = leaf("uses", "the work that rests on one entry",
             "authorlm register uses reader/newcomer")
    q.add_argument("entry", help="the entry: kind/key or its id")


def cmd_engine(args):
    """`authorlm engine`: the per-essay workflow's engines, by hand
    (authorlm/authorlm/engines/). `try` sends one turn on an essay and
    prints the structured reply and its usage; `read` serves one read
    request as an engine would get it; `catalogue` lists the requests."""
    from . import engines
    from .engines import catalogue as cat

    if args.action == "catalogue":
        for r in cat.CATALOGUE:
            print(f"{r.name}: {r.when}")
            print(ui.dim(f"  {r.verb}"))
        return
    db = _open_db(args)
    manuscript = _manuscript(db, args)
    config = _load_config(args)
    if args.action == "read":
        reader = cat.BookReader(args.workspace, manuscript["name"], config=config,
                                _db=db, _manuscript=manuscript,
                                refresh=cat.refresh_in_turns(config))
        params: dict = {}
        for pair in args.arg or []:
            key, sep, value = pair.partition("=")
            if not sep:
                sys.exit(f"error: --arg takes key=value, not '{pair}'")
            params[key] = int(value) if value.isdigit() else value
        text, entry = cat.run(reader, args.request, params)
        print(text)
        if entry["declined"]:
            sys.exit(1)
        return
    # try: the essay must be in the book; its summaries are not refreshed
    reader = cat.BookReader(args.workspace, manuscript["name"], config=config,
                            _db=db, _manuscript=manuscript, refresh=False)
    try:
        file, text = reader.essay(args.essay)
    except cat.Declined as err:
        sys.exit(f"error: {err}")
    try:
        engine = engines.get_engine(args.name, args.model)
    except (LookupError, engines.EngineError) as err:
        sys.exit(f"error: {err}")
    context = {"standing": [f"THE ESSAY BEING EDITED, {file}, as it now stands:\n\n{text}"],
               "turns": [], "session_ref": args.session_ref,
               "manuscript": manuscript["name"], "essay": file,
               "workspace": args.workspace}
    try:
        reply = engine.send(context, args.message)
    except engines.EngineError as err:
        sys.exit(f"error: {err}")
    if args.json:
        print(json.dumps({**reply, "session_ref": engine.session_ref},
                         ensure_ascii=False, indent=1))
        return
    print(ui.bold("text: ") + reply["text"])
    print(ui.bold("reason: ") + (reply["reason"] or "(none)"))
    print(ui.bold("proposed:"))
    print(reply["proposed"] if reply["proposed"] is not None else "(none)")
    print(ui.bold("suggested blurbs: ")
          + (", ".join(reply["suggested_blurbs"]) or "(none)"))
    for req in reply["requests"]:
        status = f" DECLINED: {req['declined']}" if req["declined"] else ""
        print(ui.dim(f"  request {req['name']} {json.dumps(req['args'])} "
                     f"-> {req['chars']} chars{status}"))
    u = reply["usage"]
    dollars = "unknown" if u["dollars"] is None else f"${u['dollars']:.4f}"
    print(ui.dim(f"usage: {reply['engine']} {reply['model']}: {u['input']} in, "
                 f"{u['cached']} cached, {u['output']} out; billed {dollars}; "
                 f"subscription est ${u['est_subscription']:.4f}"))
    print(ui.dim(f"session_ref: {engine.session_ref}"))


def _add_engine_parser(sub, common) -> None:
    """`authorlm engine <verb>`: try, read, catalogue."""
    p = sub.add_parser(
        "engine",
        help="the per-essay workflow's engines: send one turn by hand, serve "
             "a read request, list the read catalogue")
    verbs = p.add_subparsers(dest="action", required=True)
    q = verbs.add_parser(
        "try", parents=[common],
        help="send one turn on an essay to an engine and print the "
             "structured reply and its usage (claude-headless uses the "
             "subscription; openai-api is billed)",
        epilog='example: authorlm engine try openai-api --essay one.md '
               '--message "Tighten the first paragraph."')
    q.add_argument("name", help="engine: claude-headless, openai-api "
                                "(claude-api, codex-headless: not built yet)")
    q.add_argument("--model", help="model (default: [engines] in config.toml)")
    q.add_argument("--essay", required=True, help="the essay's file name")
    q.add_argument("--message", required=True, help="the turn's message")
    q.add_argument("--session-ref", dest="session_ref",
                   help="resume: the session_ref a previous try printed")
    q.add_argument("--json", action="store_true", help="print the reply as JSON")
    q.set_defaults(func=cmd_engine)
    q = verbs.add_parser(
        "read", parents=[common],
        help="serve one read request from the catalogue, as an engine gets "
             "it (outside the book: declined, exit 1)",
        epilog="example: authorlm engine read essay_summaries --arg file=one.md")
    q.add_argument("request", help="the request's name ('engine catalogue')")
    q.add_argument("--arg", action="append", metavar="KEY=VALUE",
                   help="a parameter, repeatable")
    q.set_defaults(func=cmd_engine)
    q = verbs.add_parser("catalogue", parents=[common],
                         help="list the read requests every engine may make")
    q.set_defaults(func=cmd_engine)


def _add_book_parser(sub, common) -> None:
    """`authorlm book <verb>`: one leaf parser per verb."""
    p = sub.add_parser(
        "book",
        help="a book as a workflow of roles, each step done by a person or "
             "an agent: what is next, the pack for a step, the record of "
             "each run, and restarting from any step")
    verbs = p.add_subparsers(dest="action", required=True)

    def leaf(name: str, text: str, example: str):
        parser = verbs.add_parser(
            name, parents=[common], help=text, description=text,
            epilog=f"example: {example}")
        parser.add_argument("--json", action="store_true",
                            help="print the board as one JSON object")
        parser.set_defaults(func=cmd_book)
        return parser

    def scope(parser) -> None:
        parser.add_argument("--scope",
                            help="the chapter or part (file name or dc- "
                                 "id); leave out for a whole-book step")

    q = leaf("init", "write the default workflow definition into the book "
                     "(_book/workflow.toml)", "authorlm book init")
    q.add_argument("--overwrite", action="store_true",
                   help="replace a definition that is already there, and "
                        "any changes made to it, with the default")
    leaf("status", "every step with its state per scope, and who is "
                   "waited on", "authorlm book status")
    leaf("next", "the step runs that can start now; marks nothing",
         "authorlm book next")
    q = leaf("start", "start a step: records the run, writes its pack to a "
                      "file and prints the path; a person's step waits and "
                      "notifies them",
             "authorlm book start draft --scope one.md")
    q.add_argument("step", help="the step id")
    scope(q)
    q.add_argument("--note", help="a short note kept with the run")
    q = leaf("done", "record what a run handed back and mark it done",
             "authorlm book done sr-0123456789ab --result-json result.json")
    q.add_argument("run_id", help="the run id (sr-…)")
    q.add_argument("--result-json", dest="result_json", metavar="FILE",
                   help="a file holding the result as one JSON object, or "
                        "- to read it from standard input")
    q = leaf("restart", "run a step again: its run and every run that "
                        "followed from it are kept and marked superseded, "
                        "and the rerun is handed the old result as "
                        "reference only",
             "authorlm book restart draft --scope one.md --reason 'the "
             "author gave the wrong year'")
    q.add_argument("step", help="the step id")
    scope(q)
    q.add_argument("--reason", required=True, help="what was wrong")
    q.add_argument("--dry-run", action="store_true", dest="dry_run",
                   help="list the runs that would be superseded and write "
                        "nothing")
    q = leaf("assign", "give a step to an agent or to a named person, in "
                       "the book's definition file",
             "authorlm book assign line-edit human:author")
    q.add_argument("step", help="the step id")
    q.add_argument("actor", help="agent, or human:<who>")
    q = leaf("show", "one run: its state, pack, result and the register "
                     "uses recorded under it",
             "authorlm book show sr-0123456789ab --json")
    q.add_argument("run_id", help="the run id (sr-…)")
    q = leaf("fail", "mark a running or waiting run failed, with the "
                     "reason; the step can then be started again",
             "authorlm book fail sr-0123456789ab --reason 'the subagent "
             "stopped before writing the chapter'")
    q.add_argument("run_id", help="the run id (sr-…)")
    q.add_argument("--reason", required=True, help="what went wrong")
    q = leaf("history", "every status change of every run, oldest first",
             "authorlm book history --step draft --scope one.md")
    scope(q)
    q.add_argument("--step", help="only this step's runs")
    q = leaf("land", "land a batch of changes in one chapter file under a "
                     "running agent step, each recorded in the change "
                     "list; only for a manuscript whose agent_edits "
                     "setting is direct, and a step whose definition says "
                     "changes_text = true",
             "authorlm book land sr-0123456789ab one.md --changes-json "
             "changes.json")
    q.add_argument("run_id", help="the run id (sr-…)")
    q.add_argument("file", help="the chapter file the changes are in")
    q.add_argument("--changes-json", dest="changes_json", metavar="FILE",
                   required=True,
                   help='a file holding a JSON list of {"old": "…", "new": '
                        '"…", "note": "…"}, or - to read it from standard '
                        "input. Each old stands exactly once in the file; "
                        "each note says why, and by what law, register "
                        "entry or filter. All land or none")
    q = leaf("draft", "write a whole first draft into a chapter file that "
                      "holds only its title, under a running agent step "
                      "(agent_edits direct); recorded as the run's "
                      "artifact, not as a change",
             "authorlm book draft sr-0123456789ab one.md --text-file "
             "draft.md")
    q.add_argument("run_id", help="the run id (sr-…)")
    q.add_argument("file", help="the chapter file to fill")
    q.add_argument("--text-file", dest="text_file", metavar="FILE",
                   required=True,
                   help="a file holding the chapter's whole text, its "
                        "title line included, or - to read it from "
                        "standard input")
    q = leaf("changes", "the change list: every change agent roles landed, "
                        "with the words before and after and the reason, "
                        "in reading order",
             "authorlm book changes --scope part-one.md --status applied")
    scope(q)
    q.add_argument("--run", help="only this run's changes (sr-…)")
    q.add_argument("--step", help="only this step's changes")
    q.add_argument("--file", help="only the changes in this chapter file")
    q.add_argument("--status", choices=["applied", "reverted"],
                   help="only changes that stand, or only those put back")
    q.add_argument("--since", metavar="TIMESTAMP",
                   help="only changes landed after this time (as a pack "
                        "prints it)")
    q = leaf("revert", "put changes back: a change is put back only while "
                       "the words it put in still stand in the file; the "
                       "change stays in the list, marked put back",
             "authorlm book revert sc-0123456789ab --reason 'I say "
             "\"practise\" on purpose'")
    q.add_argument("change_ids", nargs="*", metavar="change-id",
                   help="the change ids (sc-…)")
    q.add_argument("--run", help="put back every applied change of this "
                                 "run (sr-…)")
    q.add_argument("--reason", required=True,
                   help="why, kept word for word")
    q.add_argument("--by", default="author",
                   help="who is putting it back (default: author)")
    q = leaf("lint", "the deterministic lint over one whole chapter: each "
                     "finding with its law and the words quoted; no model "
                     "call, nothing written unless --fix",
             "authorlm book lint one.md --only spelling,footnote")
    q.add_argument("file", nargs="?", help="the chapter file")
    q.add_argument("--all", action="store_true",
                   help="every file of the book in reading order; runs "
                        "the seven proof rules (spelling, doubled-word, "
                        "spelling-variant, quote-style, footnote, "
                        "link-tracking, banned-word) unless --only names "
                        "others")
    q.add_argument("--only", action="append", metavar="RULES",
                   help="report only these rules (comma-separated, or "
                        "repeat the flag); an unknown name lists them all")
    q.add_argument("--skip", action="append", metavar="RULES",
                   help="leave these rules out")
    q.add_argument("--fix", action="store_true",
                   help="first apply lint's mechanical fixes straight into "
                        "the file and its Doc tab (quote marks to the house "
                        "style, dashes to the house form, tracking tags out "
                        "of links), listing each changed paragraph; logged "
                        "for undo on the Lint view. Then the report")
    q = leaf("lint-accept", "accept words for this manuscript's spell "
                            "check: appends them to "
                            "_lint/accepted-words.txt in the manuscript "
                            "folder; nothing else is written",
             "authorlm book lint-accept Zorblatt upaya -m SMSTTD")
    q.add_argument("words", nargs="+", metavar="word",
                   help="a word as the book spells it")
    q.add_argument("--dry-run", action="store_true", dest="dry_run",
                   help="say which words would be added and write nothing")
    q = leaf("diagram", "the workflow as a Mermaid flowchart drawn from "
                        "the definition; with --scope, each step's status "
                        "there",
             "authorlm book diagram --scope one.md")
    scope(q)


def cmd_prompts(args):
    from . import prompt_registry as pr

    if args.action == "show":
        if not args.name:
            sys.exit("usage: prompts show <name>")
        try:
            p = pr.by_name(args.name)
        except LookupError as err:
            sys.exit(f"error: {err}")
        print(ui.bold(p.name) + ui.dim(f"  — {p.location}"))
        print(ui.dim(f"used by: {p.verbs}"))
        print()
        print(p.text())
        return
    print(ui.bold("LLM prompts") + ui.dim(
        " — file prompts: edit the .md/JSON artifact, no code change; inline prompts: "
        "edit the module constant (legacy; each migrates to a file when "
        "its verb is next touched)."))
    print()
    width = max(len(p.name) for p in pr.REGISTRY)
    for p in pr.REGISTRY:
        kind = ui.green("file  ") if p.artifact_kind == "file" else ui.dim("inline")
        print(f"  {ui.cyan(p.name.ljust(width))}  {kind}  {p.location}")
        print(f"  {' ' * width}  {ui.dim(p.purpose)}")
        print(f"  {' ' * width}  {ui.dim('used by: ' + p.verbs)}")
    print(ui.dim("\n'prompts show <name>' prints one in full."))


def _find_by_prefix(db: Database, table: str, prefix: str, manuscript_id: str) -> dict:
    rows = db.all(
        f"SELECT * FROM {table} WHERE manuscript_id = ? AND id LIKE ?",
        (manuscript_id, f"%{prefix}%"),
    )
    if not rows:
        sys.exit(f"error: no {table} row matching '{prefix}'.")
    if len(rows) > 1:
        sys.exit(f"error: '{prefix}' is ambiguous ({len(rows)} matches).")
    return dict(rows[0])


TRIAGE_KINDS = {
    "c": "concept", "o": "objection", "e": "example",
    "m": "metaphor", "q": "question", "h": "historical_reference",
    "t": "mathematical_construct",
}


def _prefix_choice(choice: str, options) -> tuple[str | None, list[str]]:
    """Resolve typed input against option names by unambiguous prefix.
    Prefixes need ≥2 characters so the single-letter command keys
    (k/r/f/a/s/x…) stay reserved. Returns (match, ambiguous_matches)."""
    if choice in options:
        return choice, []
    if len(choice) < 2:
        return None, []
    matches = sorted(o for o in options if o.startswith(choice))
    if len(matches) == 1:
        return matches[0], []
    return None, matches


def _unconfirmed_nodes(db: Database, mid: str) -> list[dict]:
    return [
        dict(node) for node in db.all(
            "SELECT * FROM concept_nodes WHERE manuscript_id = ? AND status != 'retired' "
            "ORDER BY created_at",
            (mid,),
        )
        if (meta := loads(node["metadata"], {})).get("origin") == "extracted"
        and not meta.get("confirmed")
    ]


def _confirm_node(db: Database, mid: str, node: dict, new_kind: str | None) -> None:
    action = "retype" if new_kind and new_kind != node["kind"] else "keep"
    triage_service.apply_one(
        db, {"id": mid}, "concepts", node, action,
        {"kind": new_kind} if action == "retype" else {})


def _retire_node(db: Database, mid: str, node: dict) -> int:
    result = triage_service.apply_one(
        db, {"id": mid}, "concepts", node, "retire")
    return result["edges_retired"]


@contextlib.contextmanager
def _ephemeral_history():
    """Keystrokes typed at inner prompts (triage keys, notes rewording)
    are working input, not commands — pop whatever readline recorded
    inside the block so the shell's up-arrow history stays clean."""
    if not sys.stdin.isatty() and "readline" not in sys.modules:
        yield
        return
    try:
        import readline
    except ImportError:
        yield
        return
    start = readline.get_current_history_length()
    try:
        yield
    finally:
        while readline.get_current_history_length() > start:
            readline.remove_history_item(
                readline.get_current_history_length() - 1)


@contextlib.contextmanager
def _concept_name_completion(db: Database, mid: str):
    """Tab-completion over live concept names and aliases, for prompts
    that read a concept name (triage's 'alias of>'). Names contain
    spaces, so the whole line is the completion unit; matching is
    case-insensitive prefix. Completer state is restored on exit."""
    if not sys.stdin.isatty():
        yield
        return
    try:
        import readline
    except ImportError:
        yield
        return

    matches: list[str] = []

    def complete(text: str, state: int):
        if state == 0:
            lowered = text.lower()
            names: set[str] = set()
            for row in db.all(
                "SELECT name, aliases FROM concept_nodes "
                "WHERE manuscript_id = ? AND status != 'retired'",
                (mid,),
            ):
                names.add(row["name"])
                names.update(loads(row["aliases"], []))
            matches[:] = sorted(
                n for n in names if n.lower().startswith(lowered))
        return matches[state] if state < len(matches) else None

    old_completer = readline.get_completer()
    old_delims = readline.get_completer_delims()
    readline.set_completer(complete)
    readline.set_completer_delims("\n")
    if getattr(readline, "backend", "") == "editline" \
            or "libedit" in (readline.__doc__ or ""):
        readline.parse_and_bind("bind ^I rl_complete")
    else:
        readline.parse_and_bind("tab: complete")
    try:
        yield
    finally:
        readline.set_completer(old_completer)
        readline.set_completer_delims(old_delims)


def _run_triage(db: Database, mid: str) -> None:
    nodes = _unconfirmed_nodes(db, mid)
    if not nodes:
        print("Nothing to triage — no unconfirmed extracted concepts.")
        return
    print(f"{len(nodes)} unconfirmed concept(s).")
    print(ui.dim(triage_service.CONCEPT_TRIAGE_HELP))
    import textwrap

    kept = retyped = retired = skipped = merged = 0
    for index, node in enumerate(nodes, start=1):
        where = f", in {node['introduced_in']}" if node["introduced_in"] else ""
        name_line = (f"{ui.dim(f'[{index}/{len(nodes)}]')} {ui.bold(node['name'])} "
                     f"({node['kind']}{where})")
        print(name_line)
        # Full notes, never truncated — triage judgments need the whole
        # definition, not a preview.
        note_lines = 0
        if node["notes"]:
            wrapped = textwrap.fill(
                node["notes"], width=76,
                initial_indent="    ", subsequent_indent="    ",
            )
            note_lines = wrapped.count("\n") + 1
            print(ui.dim(wrapped))

        def echo(suffix: str, clean: bool, note_lines: int = note_lines,
                 name_line: str = name_line) -> None:
            """Confirm the decision on the name line itself (TTY: rewrite it,
            keep the notes block, erase the keystroke line; otherwise print
            below)."""
            if ui.is_tty() and clean:
                print(f"\033[{note_lines + 2}A\r\033[2K{name_line} {suffix}")
                if note_lines:
                    print(f"\033[{note_lines}B", end="")
                print("\033[2K\r", end="", flush=True)
            else:
                print(f"  {suffix}")

        clean = True  # no reprompt lines between item and answer yet
        while True:
            try:
                choice = input("> ").strip().lower()
            except EOFError:
                choice = "x"
            if choice in ("k", "keep"):
                _confirm_node(db, mid, node, None)
                kept += 1
                echo(ui.green("(kept)"), clean)
                break
            if choice in ("r", "retire"):
                _retire_node(db, mid, node)
                retired += 1
                echo(ui.yellow("(retired)"), clean)
                break
            if choice in ("s", "skip", ""):
                skipped += 1
                echo(ui.dim("(skipped)"), clean)
                break
            if choice in ("a", "alias"):
                try:
                    with _concept_name_completion(db, mid):
                        canonical_name = input("  alias of> ").strip()
                except EOFError:
                    canonical_name = ""
                canonical = cg.get_concept(db, mid, canonical_name) \
                    if canonical_name else None
                if not canonical or canonical["id"] == node["id"]:
                    print(ui.dim("  ? name an existing, different concept"))
                    clean = False
                    continue
                result = triage_service.apply_one(
                    db, {"id": mid}, "concepts", dict(node), "alias",
                    {"canonical_id": canonical["id"]})
                merged += 1
                echo(ui.cyan(
                    f"(→ alias of '{canonical['name']}', "
                    f"{result['repointed']} edge(s) re-pointed, "
                    f"{result['dropped']} retired)"), clean)
                break
            if choice in ("n", "notes", "reword"):
                try:
                    new_notes = input("  notes> ").strip()
                except EOFError:
                    new_notes = ""
                if new_notes:
                    triage_service.apply_one(
                        db, {"id": mid}, "concepts", node, "reword_notes",
                        {"notes": new_notes})
                    node["notes"] = new_notes
                    print(f"  {ui.cyan('(notes updated)')}")
                    print(ui.dim(textwrap.fill(
                        new_notes, width=76,
                        initial_indent="    ", subsequent_indent="    ",
                    )))
                else:
                    print(ui.dim("  (unchanged)"))
                clean = False
                continue  # still undecided — choose k/r/s/kind for this concept
            if choice in ("x", "quit"):
                skipped += len(nodes) - index + 1
                print(f"Triage: kept {kept}, retyped {retyped}, retired {retired}, "
                      f"merged {merged}, skipped {skipped}.")
                return
            kind = TRIAGE_KINDS.get(choice)
            if not kind:
                kind, ambiguous = _prefix_choice(choice, cg.NODE_KINDS)
                if ambiguous:
                    print(ui.dim("  ? ambiguous: " + " / ".join(ambiguous)))
                    clean = False
                    continue
            if kind:
                _confirm_node(db, mid, node, kind)
                retyped += 1
                echo(ui.cyan(f"(→ {kind})"), clean)
                break
            print(ui.dim("  ? use k / r / s / a / x, a kind key (c o e m q h t), "
                         "or a kind prefix (e.g. syl)"))
            clean = False
    print(f"Triage: kept {kept}, retyped {retyped}, retired {retired}, "
          f"merged {merged}, skipped {skipped}.")


def _run_edge_triage(db: Database, mid: str) -> None:
    from .concepts import VALID_RELATIONS

    relations = sorted(VALID_RELATIONS)
    edges = [dict(e) for e in db.all(
        "SELECT * FROM concept_edges WHERE manuscript_id = ? AND status = 'inferred' "
        "ORDER BY created_at",
        (mid,),
    )]
    if not edges:
        print("Nothing to triage — no inferred relationships.")
        return
    print(f"{len(edges)} inferred relationship(s).")
    print(ui.dim(triage_service.EDGE_TRIAGE_HELP + ":"))
    print(ui.dim("  " + "  ".join(
        f"[{number}]{relation}" for number, relation in enumerate(relations, start=1)
    )))
    confirmed = retyped = rejected = skipped = merged = 0
    for index, edge in enumerate(edges, start=1):
        current = db.one("SELECT * FROM concept_edges WHERE id = ?", (edge["id"],))
        if not current or current["status"] != "inferred":
            continue  # settled as a side effect of an earlier merge this run
        edge = dict(current)
        from_id, to_id = edge["from_node"], edge["to_node"]
        from_name, to_name = cg.node_name(db, from_id), cg.node_name(db, to_id)
        support = ui.dim(f"  ×{edge['support']}") if edge["relation"] == "co_occurs" else ""
        print(f"{ui.dim(f'[{index}/{len(edges)}]')} {ui.bold(from_name)} "
              f"—{ui.cyan(edge['relation'])}→ {ui.bold(to_name)}{support}")
        flipped = False

        def settle(relation: str, *, retyped: bool = False) -> None:
            action = "flip" if flipped else ("retype" if retyped else "keep")
            params = {"relation": relation} if retyped else {}
            triage_service.apply_one(
                db, {"id": mid}, "edges", edge, action, params)

        while True:
            try:
                choice = input("> ").strip().lower()
            except EOFError:
                choice = "x"
            current_from = to_name if flipped else from_name
            current_to = from_name if flipped else to_name
            if choice in ("k", "keep", "confirm"):
                settle(edge["relation"])
                confirmed += 1
                description = f"{current_from} —{edge['relation']}→ {current_to}"
                print(f"  {ui.green(f'(confirmed: {description})')}")
                break
            if choice in ("r", "reject"):
                triage_service.apply_one(
                    db, {"id": mid}, "edges", edge, "reject")
                rejected += 1
                print(f"  {ui.yellow('(rejected)')}")
                break
            if choice in ("f", "flip"):
                flipped = not flipped
                print(ui.dim(f"  direction now: {current_to} → {current_from}"))
                continue
            if choice in ("a", "alias"):
                keep = input(f"  canonical? [1] {current_from}  [2] {current_to} "
                             "> ").strip()
                if keep not in ("1", "2"):
                    print(ui.dim("  ? 1 or 2"))
                    continue
                cf_id = to_id if flipped else from_id
                ct_id = from_id if flipped else to_id
                canon_id, dup_id = (cf_id, ct_id) if keep == "1" else (ct_id, cf_id)
                canonical = dict(db.one(
                    "SELECT * FROM concept_nodes WHERE id = ?", (canon_id,)))
                duplicate = dict(db.one(
                    "SELECT * FROM concept_nodes WHERE id = ?", (dup_id,)))
                result = triage_service.apply_one(
                    db, {"id": mid}, "edges", edge, "alias",
                    {"canonical_id": canonical["id"]})
                merged += 1
                summary = (f"(merged '{duplicate['name']}' into "
                           f"'{canonical['name']}': {result['repointed']} "
                           f"edge(s) re-pointed, {result['dropped']} retired)")
                print(f"  {ui.cyan(summary)}")
                break
            if choice in ("s", "skip", ""):
                skipped += 1
                break
            if choice in ("x", "quit"):
                skipped += len(edges) - index + 1
                print(f"Edge triage: confirmed {confirmed}, retyped {retyped}, "
                      f"rejected {rejected}, merged {merged}, skipped {skipped}.")
                return
            relation = None
            if choice.isdigit() and 1 <= int(choice) <= len(relations):
                relation = relations[int(choice) - 1]
            else:
                relation, ambiguous = _prefix_choice(choice, VALID_RELATIONS)
                if ambiguous:
                    print(ui.dim("  ? ambiguous: " + " / ".join(ambiguous)))
                    continue
            if relation:
                settle(relation, retyped=True)
                retyped += 1
                description = f"{current_from} —{relation}→ {current_to}"
                print(f"  {ui.cyan(f'(→ {description})')}")
                break
            print(ui.dim("  ? use k / r / f / a / s / x, a relation number, "
                         "its name, or a unique prefix (ans, cre, dep, ref…)"))
    print(f"Edge triage: confirmed {confirmed}, retyped {retyped}, "
          f"rejected {rejected}, merged {merged}, skipped {skipped}.")


def _run_deterministic_triage(db: Database, manuscript: dict, *,
                              run_nodes: bool, run_edges: bool,
                              apply: bool) -> None:
    from . import triage_rules
    from .revisions import read_manuscript_files

    files = read_manuscript_files(Path(manuscript["path"]))
    result = triage_rules.plan(
        db, manuscript, files,
        include_concepts=run_nodes, include_edges=run_edges)
    decisions = result["decisions"]
    for triage_type, heading in (("concepts", "Concepts"), ("edges", "Edges")):
        rows = [item for item in decisions if item["triage_type"] == triage_type]
        if not rows:
            continue
        print(ui.bold(f"{heading} ({len(rows)}):"))
        for item in rows:
            print(f"  {item['action']} {item['object_label']}"
                  + ui.dim(f" - {item['rule_label']}: {item['reason']}"))
    for item in result["protected"]:
        print(ui.dim(f"protected {item['object_label']} - {item['reason']}"))
    if not decisions:
        print("Deterministic triage found no mechanically safe decisions.")
        return
    if not apply:
        print(ui.dim(
            f"Report only - {len(decisions)} decision(s). Re-run with "
            "--deterministic --apply to execute them atomically."))
        return

    applied = triage_service.apply_deterministic(db, manuscript, decisions)
    action_counts = {
        action: sum(item["action"] == action for item in decisions)
        for action in {item["action"] for item in decisions}
    }
    summary = ", ".join(
        f"{count} {action}{'' if count == 1 else 's'}"
        for action, count in sorted(action_counts.items()))
    print(ui.green(f"Applied {applied['count']} deterministic decision(s): "
                   f"{summary}."))


def cmd_concept(args):
    db = _open_db(args)
    manuscript = _manuscript(db, args)
    mid = manuscript["id"]
    if args.action == "add":
        row = cg.add_concept(db, mid, args.name, kind=args.kind or "concept", notes=args.notes)
        print(f"Concept [{row['id'][:8]}] '{row['name']}' ({row['kind']}, {row['status']})")
    elif args.action == "link":
        row = cg.link_concepts(db, mid, args.from_name, args.relation, args.to_name)
        print(
            f"Edge [{row['id'][:8]}]: {args.from_name} —{args.relation}→ {args.to_name} "
            f"({row['status']})"
        )
    elif args.action == "confirm":
        if args.all or args.all_kind:
            nodes = _unconfirmed_nodes(db, mid)
            if args.all_kind:
                nodes = [n for n in nodes if n["kind"] == args.all_kind]
            for node in nodes:
                _confirm_node(db, mid, node, None)
            print(f"Confirmed {len(nodes)} concept(s)"
                  + (f" of kind {args.all_kind}" if args.all_kind else "") + ".")
            return
        # A concept name confirms an extracted node; otherwise the argument
        # is an edge id prefix, confirming an inferred relationship.
        node = cg.get_concept(db, mid, args.name)
        if node:
            _confirm_node(db, mid, dict(node), args.kind)
            print(f"Confirmed concept '{node['name']}' ({args.kind or node['kind']}).")
        else:
            edge = _find_by_prefix(db, "concept_edges", args.name, mid)
            db.update(
                "concept_edges", edge["id"],
                {"relation": args.relation or edge["relation"], "status": "declared"},
            )
            print(
                f"Confirmed: {cg.node_name(db, edge['from_node'])} "
                f"—{args.relation or edge['relation']}→ {cg.node_name(db, edge['to_node'])}"
            )
    elif args.action == "unconfirm":
        # Undo a confirmation: back to hypothesis status, so it re-enters
        # triage for a fresh decision.
        node = cg.get_concept(db, mid, args.name)
        if node:
            meta = loads(node["metadata"], {})
            meta.update(origin=meta.get("origin", "extracted"), confirmed=False)
            db.update("concept_nodes", node["id"], {"metadata": json.dumps(meta)})
            print(f"'{node['name']}' is unconfirmed again — it will reappear in "
                  "concept triage.")
        else:
            edge = _find_by_prefix(db, "concept_edges", args.name, mid)
            db.update("concept_edges", edge["id"], {"status": "inferred"})
            print(
                f"Back to hypothesis: {cg.node_name(db, edge['from_node'])} "
                f"—{edge['relation']}→ {cg.node_name(db, edge['to_node'])} "
                "— it will reappear in 'concept triage --edges'."
            )
    elif args.action == "reject-edge":
        edge = _find_by_prefix(db, "concept_edges", args.name, mid)
        db.update("concept_edges", edge["id"], {"status": "rejected"})
        print("Edge rejected (kept for history).")
    elif args.action == "retire":
        if args.all_kind:
            # Bulk retire is deliberately limited to unconfirmed extracted
            # nodes — confirmed knowledge is retired one name at a time.
            nodes = [n for n in _unconfirmed_nodes(db, mid) if n["kind"] == args.all_kind]
            for node in nodes:
                _retire_node(db, mid, node)
            print(f"Retired {len(nodes)} unconfirmed concept(s) of kind {args.all_kind}.")
            return
        for name in args.names:
            node = cg.get_concept(db, mid, name)
            if not node:
                node = _find_by_prefix(db, "concept_nodes", name, mid)
            if node["status"] == "retired":
                sys.exit(f"error: '{node['name']}' is already retired.")
            edges_retired = _retire_node(db, mid, dict(node))
            print(
                f"Retired '{node['name']}' and {edges_retired} related edge(s). "
                f"Kept for history; undo with: concept revive {node['name']!r}"
            )
    elif args.action == "revive":
        # The inverse of retire (a stray 'r' in triage is a real failure
        # mode): restore status, location, and this retirement's collateral
        # edges — no hand surgery.
        for name in args.names:
            row = db.one("SELECT * FROM concept_nodes WHERE manuscript_id = ? "
                         "AND lower(name) = lower(?) AND status = 'retired'",
                         (mid, name))
            if not row:
                sys.exit(f"error: no retired concept named '{name}'.")
            result = cg.revive_concept(db, mid, dict(row))
            where = (f" in {result['introduced_in']}" if result["introduced_in"]
                     else "")
            print(ui.green(f"revived '{row['name']}'")
                  + ui.dim(f" → {result['status']}{where}; "
                           f"{result['edges_revived']} edge(s) restored"))
    elif args.action == "edit":
        node = cg.get_concept(db, mid, args.name)
        if not node:
            node = _find_by_prefix(db, "concept_nodes", args.name, mid)
        changes = {}
        if args.notes is not None:
            changes["notes"] = args.notes
        if args.kind:
            changes["kind"] = args.kind
        db.update("concept_nodes", node["id"], changes)
        print(f"Updated '{node['name']}'"
              + (f" — kind: {args.kind}" if args.kind else "")
              + (f" — notes: {ui.shorten(args.notes, 60)}" if args.notes is not None else "")
              + ".")
    elif args.action == "alias":
        node = cg.get_concept(db, mid, args.name)
        if not node:
            sys.exit(f"No concept named '{args.name}'.")
        node = dict(node)
        removing = getattr(args, "remove", None)
        try:
            for alias in (removing or args.params[1:]):
                node = (cg.remove_alias(db, mid, node, alias) if removing
                        else cg.add_alias(db, mid, node, alias))
        except ValueError as err:
            sys.exit(str(err))
        remaining = cg.node_aliases(node)
        if removing:
            print(f"'{node['name']}' aliases now: "
                  + (", ".join(remaining) if remaining else "(none)"))
        else:
            print(f"'{node['name']}' also answers to: {', '.join(remaining)}")
    elif args.action == "merge":
        try:
            result = api.merge_concepts(db, manuscript,
                                        args.params[0], args.params[1])
        except (LookupError, ValueError) as err:
            sys.exit(str(err))
        print(f"Merged '{args.params[1]}' into '{result['canonical']}' — "
              f"{result['repointed']} edge(s) re-pointed, "
              f"{result['dropped']} retired.")
        print(f"'{result['canonical']}' also answers to: "
              f"{', '.join(result['aliases'])}")
    elif args.action == "show":
        node = cg.get_concept(db, mid, args.name)
        if not node:
            node = _find_by_prefix(db, "concept_nodes", args.name, mid)
        meta = loads(node["metadata"], {})
        print(f"{ui.bold(node['name'])}  [{node['id']}]")
        print(f"  kind: {node['kind']}   status: {node['status']}"
              + (f"   introduced in: {node['introduced_in']}" if node["introduced_in"] else ""))
        if cg.node_aliases(node):
            print(f"  aliases: {', '.join(cg.node_aliases(node))}")
        if meta.get("origin") == "extracted":
            state = "confirmed" if meta.get("confirmed") else "unconfirmed"
            print(f"  origin: extracted ({state})")
        if node["notes"]:
            print(f"  notes: {node['notes']}")
        edges = db.all(
            "SELECT * FROM concept_edges WHERE manuscript_id = ? "
            "AND status NOT IN ('rejected', 'retired') "
            "AND (from_node = ? OR to_node = ?)",
            (mid, node["id"], node["id"]),
        )
        for edge in edges:
            support = f" ×{edge['support']}" if edge["relation"] == "co_occurs" else ""
            print(f"  {ui.dim('[' + edge['id'][:8] + ']')} "
                  f"{cg.node_name(db, edge['from_node'])} —{edge['relation']}→ "
                  f"{cg.node_name(db, edge['to_node'])} ({edge['status']}{support})")
    elif args.action == "triage":
        run_nodes = args.nodes or not args.edges
        run_edges = args.edges or not args.nodes
        if args.deterministic:
            _run_deterministic_triage(
                db, manuscript, run_nodes=run_nodes, run_edges=run_edges,
                apply=args.apply)
            return
        with _ephemeral_history():
            if run_nodes:
                _run_triage(db, mid)
            if run_edges:
                _run_edge_triage(db, mid)
    else:  # list / graph
        node_filter = "" if args.all else " AND status != 'retired'"
        nodes = db.all(
            f"SELECT * FROM concept_nodes WHERE manuscript_id = ?{node_filter}", (mid,)
        )
        if not nodes:
            print("Concept Graph is empty.")
            return
        print("Concepts:")
        for node in nodes:
            where = f", introduced in {node['introduced_in']}" if node["introduced_in"] else ""
            meta = loads(node["metadata"], {})
            unconfirmed = (
                ", unconfirmed"
                if meta.get("origin") == "extracted" and not meta.get("confirmed")
                else ""
            )
            notes = ui.dim(f" — {ui.shorten(node['notes'], 60)}") if node["notes"] else ""
            print(f"  [{node['id'][:8]}] {node['name']} "
                  f"({node['kind']}, {node['status']}{unconfirmed}{where}){notes}")
        edge_filter = "" if args.all else " AND status NOT IN ('rejected', 'retired')"
        edges = db.all(
            f"SELECT * FROM concept_edges WHERE manuscript_id = ?{edge_filter}",
            (mid,),
        )
        if edges:
            print("Relationships:")
            for edge in edges:
                support = f", support {edge['support']}" if edge["status"] == "inferred" else ""
                print(
                    f"  [{edge['id'][:8]}] {cg.node_name(db, edge['from_node'])} "
                    f"—{edge['relation']}→ {cg.node_name(db, edge['to_node'])} "
                    f"({edge['status']}{support})"
                )


def cmd_collect(args):
    from . import api

    db = _open_db(args)
    manuscript = _manuscript(db, args)
    report = api.collect(db, manuscript, _load_config(args),
                         auto=getattr(args, "auto", False))
    _print_collect_report(report)
    return report


def _print_open_directives(rows: list[dict]) -> None:
    """The open [Footnote: …] / [Explain: …] / [Suggestion: …] tags, per
    file — collect's report and `footnote list` / `explain list` /
    `suggestion list` alike."""
    by_file: dict[str, list[dict]] = {}
    for row in rows:
        by_file.setdefault(row["file"], []).append(row)
    for file, tags in by_file.items():
        kinds = {}
        for t in tags:
            kinds[t["kind"]] = kinds.get(t["kind"], 0) + 1
        summary = ", ".join(f"{n} open {k} tag{'s' if n != 1 else ''}"
                            for k, n in kinds.items())
        print(ui.yellow(f"{file}: {summary}"))
        for t in tags:
            label = f" | label: {t['label']}" if t.get("label") else ""
            print(f"  • #{t['n']} line {t['line']}  "
                  f"[{t['kind'].title()}: {t['gist']}{label}]")
    if rows:
        print(ui.dim("  Draft in chat; land with 'footnote apply' / "
                     "'explain apply' / 'suggestion apply <file> --tag N "
                     "--text …' (a suggestion: or --decline N='reason')."))


def _print_media_not_ready(rows: list[dict]) -> None:
    """Clips, collages and montages not ready, per file (docs/video-clips-design.md
    §8e) — collect's report."""
    by_file: dict[str, list[dict]] = {}
    for row in rows:
        by_file.setdefault(row["file"], []).append(row)
    for file, items in by_file.items():
        drafts = sum(1 for r in items if r["status"] == "draft")
        bad = len(items) - drafts
        parts = ([f"{drafts} draft clip{'s' if drafts != 1 else ''}"] if drafts
                 else []) + ([f"{bad} invalid"] if bad else [])
        print(ui.yellow(f"{file}: {', '.join(parts)}"))
        for r in items:
            where = f"line {r['line']}  " if r["line"] else ""
            what = (f"{r['kind']} {r['key']}" if r["key"] else r["kind"])
            note = "; ".join(r["problems"]) + (
                " — draft it in chat" if r["status"] == "draft" else "")
            print(f"  • {where}{what}: {note}")
    print(ui.dim("  'media list' for the full entries."))


def cmd_media(args):
    """`media list [file] [--key K] [--json]` — every clip, collage,
    montage and illustration with what AuthorLM knows about it
    (docs/video-clips-design.md §8f, §8g). Read-only; paths, never bytes."""
    import json
    from pathlib import Path

    from . import media

    db = _open_db(args)
    manuscript = _manuscript(db, args)
    listing = media.list_media(Path(manuscript["path"]),
                               [args.file] if args.file else None, args.key)
    if args.json:
        print(json.dumps(listing, indent=2, ensure_ascii=False))
        return
    if not listing["media"] and not listing["problems"]:
        print("No clips, collages, montages or illustrations.")
        return
    file = None
    for e in listing["media"]:
        if e["file"] != file:
            file = e["file"]
            print(ui.bold(file))
        if e["kind"] == "clip":
            shape = e["shape"] + ("/" + e["kind_of"]) + (
                ", YouTube brief" if e["spec_kind"] == "youtube_brief" else
                ", generation spec" if e["spec_kind"] == "generation_spec"
                else "")
            extra = (f"  ~{e['estimated_seconds']}s under "
                     f"{len(e['words'].split())} words"
                     if e["shape"] == "span" else "")
        elif e["kind"] in ("collage", "montage"):
            shape = f"{len(e['children'])} clips"
            extra = f"  «{e['title']}»" + (
                f"  ~{e['estimated_seconds']}s under "
                f"{len(e['words'].split())} words"
                if e["kind"] == "montage" else "")
        else:
            shape = "image"
            extra = f"  {e['chosen']}" if e.get("chosen") else ""
        status = e["status"]
        colour = (ui.green if status == "ready" else
                  ui.yellow if status in ("draft", "unrendered") else ui.red)
        print(f"  {e['line']:>4}  {e['kind']:<12} {colour(status):<8} "
              f"{e['key']}  ({shape}){extra}")
        for err in e["errors"]:
            print(ui.red(f"          {err}"))
        for reason in e.get("draft_reasons", []):
            print(ui.yellow(f"          {reason}"))
        for w in e["warnings"]:
            print(ui.dim(f"          {w}"))
    for p in listing["problems"]:
        print(ui.red(p))
    if listing["keys_provisional"]:
        print(ui.dim("Clips without ⇢ get their key at the next collect."))


def _print_landed(row: dict) -> None:
    what = {"youtube_brief": "YouTube brief", "generation_spec":
            "generation spec", "note": "note"}[row["spec_kind"]]
    state = "ready" if not row["reasons"] else "a draft"
    print(f"{what[0].upper() + what[1:]} landed for {row['key']} ({state})"
          + (f": {row['spec_path']}" if row.get("spec_path") else "."))
    for reason in row["reasons"]:
        print(ui.yellow(f"  {reason}"))


def _clip_take_verbs(args, db, manuscript, root) -> None:
    """`clip ensure|job|pick|attach|edit` (docs/video-clips-design.md §8c, §8f).
    Paths only, never bytes."""
    import json
    from pathlib import Path

    from . import media_gen

    if not args.key:
        sys.exit(f"usage: clip {args.action} <key|job-id> …")
    try:
        if args.action == "job":
            print(json.dumps(media_gen.poll(manuscript, args.key), indent=1))
            return
        if args.action == "pick":
            if not args.take:
                sys.exit("usage: clip pick <key> --take NN")
            out = media_gen.pick(root, args.key, args.take)
            print(f"{out['key']}: chosen {out['chosen']}")
            return
        if args.action == "attach":
            if not args.spec_file:
                sys.exit("usage: clip attach <key> --file VIDEO.mp4")
            out = media_gen.attach(root, args.key, Path(args.spec_file))
            print(f"{out['key']}: attached {out['path']}")
            return
        if args.action == "edit":
            _clip_edit(args, manuscript, media_gen)
            return
        plan = media_gen.plan(db, manuscript, args.key, args.model)
    except (LookupError, ValueError, RuntimeError) as err:
        sys.exit(str(err))
    if getattr(args, "json", False):
        # podlm's shape (docs/video-clips-design.md §1a: every verb once in
        # api, CLI --json for other envs): the plan, and the job when one
        # was started. Spends only with --generate, as the text road does.
        out = {"plan": plan, "job": None}
        if args.generate and not args.dry_run:
            try:
                out["job"] = media_gen.start(db, manuscript, args.key, args.model,
                                             force=args.force)
                out["overrode"] = plan["over_cap"] if args.force else []
            except (ValueError, RuntimeError) as err:
                sys.exit(str(err))
        print(json.dumps(out, indent=1))
        return
    if plan["fresh_takes"] and not args.generate:
        for t in plan["fresh_takes"]:
            print(t["path"])
        return
    print(f"{plan['key']}: {plan['model']}, {plan['duration']}s at "
          f"{plan['resolution']} {plan['aspect_ratio']} — about "
          f"${plan['est_usd']:.2f} (today so far ${plan['day_spent_usd']:.2f})")
    if plan["references"] or plan["first_frame"]:
        print(ui.dim("  images: " + ", ".join(
            x for x in [plan["first_frame"], plan["last_frame"],
                        *plan["references"]] if x)))
    for reason in plan["reasons"]:
        print(ui.red(f"  {reason}"))
    if not args.force:
        for cap in plan["over_cap"]:
            print(ui.yellow(f"  {cap} — needs --force"))
    if args.dry_run or not args.generate:
        if args.dry_run:
            print(ui.dim("--- prompt ---\n" + plan["prompt"]))
        if not args.generate:
            print(ui.dim("No fresh take. '--generate' starts one (billed)."))
        return
    try:
        job = media_gen.start(db, manuscript, args.key, args.model,
                              force=args.force)
    except (ValueError, RuntimeError) as err:
        sys.exit(str(err))
    _print_caps_overridden(plan, args)
    print(f"Started job {job['id']} (about ${job['est_usd']:.2f}). "
          f"'clip job {job['id']}' checks it and downloads the take.")


def _print_caps_overridden(plan: dict, args) -> None:
    """--force names what it went past (metalm guidelines/cli.md)."""
    if args.force:
        for cap in plan["over_cap"]:
            print(ui.yellow(f"--force: went past the spend cap: {cap}"))


def _clip_edit(args, manuscript, media_gen) -> None:
    """`clip edit <key> --take NN --text "…"`: revise an Omni take. Shows
    the cost unless --generate (billed); the revision lands as take eNN."""
    if not args.take or not args.text:
        sys.exit('usage: clip edit <key> --take NN --text "what to change" '
                 "[--generate]")
    p = media_gen.edit_plan(manuscript, args.key, args.take, args.text)
    if getattr(args, "json", False):
        # podlm's shape, as `clip ensure --json`: the plan, and the job
        # when --generate started one.
        out = {"plan": p, "job": None}
        if args.generate and not args.dry_run:
            out["job"] = media_gen.edit_start(manuscript, args.key, args.take,
                                              args.text, force=args.force)
            out["overrode"] = p["over_cap"] if args.force else []
        print(json.dumps(out, indent=1))
        return
    print(f"{p['key']}: revise {p['take']} with {p['model']} — about "
          f"${p['est_usd']:.2f} (today so far ${p['day_spent_usd']:.2f})")
    print(ui.dim(f"  prompt: {p['prompt']}"))
    for reason in p["reasons"]:
        print(ui.red(f"  {reason}"))
    if not args.force:
        for cap in p["over_cap"]:
            print(ui.yellow(f"  {cap} — needs --force"))
    if not args.generate or args.dry_run:
        print(ui.dim("'--generate' starts the revision (billed)."))
        return
    job = media_gen.edit_start(manuscript, args.key, args.take, args.text,
                               force=args.force)
    _print_caps_overridden(p, args)
    print(f"Started job {job['id']} (about ${job['est_usd']:.2f}). "
          f"'clip job {job['id']}' checks it and downloads the take.")


def cmd_clip(args):
    """`clip spec <key> --text …|--file F` (or `--batch specs.json`) lands
    a spec — directly when the file is local, as pending forms in the Doc
    tab when it is checked out; `clip resolve <file>` finishes that road;
    `clip set <key> --youtube URL --start m:ss --end m:ss …` writes
    confirmed fields (docs/video-clips-design.md §8e). `set` leaves a
    checked-out file alone: pull first, run it, then push."""
    import json
    from pathlib import Path

    from . import directives, media, media_road

    db = _open_db(args)
    manuscript = _manuscript(db, args)
    root = Path(manuscript["path"])

    def _services():
        from . import gdocs as _gd

        config = _load_config(args)
        return (_gd.get_service(config, args.workspace, interactive=True),
                _gd.get_docs_service(config, args.workspace, interactive=True))

    if args.action in ("ensure", "job", "pick", "attach", "edit"):
        _clip_take_verbs(args, db, manuscript, root)
        return
    if args.action == "resolve":
        out = media_road.resolve_specs(db, manuscript, _load_config(args),
                                       args.key, _services)
        for row in out["landed"]:
            _print_landed(row)
        if out["declined"]:
            print(f"{out['declined']} form(s) declined — those specs are unchanged.")
        for w in out["warnings"]:
            print(ui.yellow(w))
        if out["url"]:
            print(f"Tab pushed: {out['url']}")
        return
    if args.action == "spec":
        if args.batch:
            specs = json.loads(Path(args.batch).read_text(encoding="utf-8"))
        else:
            if not args.key or bool(args.text) == bool(args.spec_file):
                sys.exit("usage: clip spec <key> --text '…' | --file SPEC.md, "
                         "or clip spec --batch specs.json ({key: spec})")
            specs = {args.key: args.text if args.text else
                     Path(args.spec_file).read_text(encoding="utf-8")}
        try:
            files = {media.find_clip(root, k)["file"] for k in specs}
        except LookupError as err:
            sys.exit(str(err))
        if any(directives._checked_out(db, manuscript, f) for f in files):
            out = media_road.stage_specs(db, manuscript, specs, _services,
                                         supersede=args.supersede)
            if out["withdrawn"]:
                print(f"{out['withdrawn']} earlier form(s) withdrawn.")
            print(f"{len(out['staged'])} spec form(s) written into the "
                  f"{out['file']} tab — read and edit them there, then "
                  f"'clip resolve {out['file']}'.")
            for key, why in out["failed"]:
                print(ui.red(f"  {key}: {why}"))
            if out["url"]:
                print(out["url"])
            return
        for key, text in specs.items():
            _print_landed(media.set_spec(root, key, text))
        return
    if not args.key:
        sys.exit("usage: clip set <key> --youtube URL --start m:ss --end m:ss …")
    try:
        clip = media.find_clip(root, args.key)
    except LookupError as err:
        sys.exit(str(err))
    if directives._checked_out(db, manuscript, clip["file"]):
        sys.exit(f"{clip['file']} is checked out to the Doc — 'doc pull "
                 f"{clip['file']}' first, run this again, then 'doc push'.")
    updates = {name: getattr(args, name) for name in
               ("youtube", "start", "end", "use", "text", "cast", "prior",
                "look", "audio") if getattr(args, name) is not None}
    for name in args.clear or []:
        updates[name] = None
    if not updates:
        sys.exit("usage: clip set <key> [--youtube URL] [--start T] [--end T] "
                 "[--use PATH] [--text '…'] [--cast a,b] [--prior KEY] "
                 "[--look NAME] [--clear FIELD]…")
    try:
        out = media.set_fields(root, args.key, updates)
    except ValueError as err:
        sys.exit(str(err))
    print(f"{out['file']}:{out['line']}  {out['tag']}")
    entry = media.list_media(root, [out["file"]], args.key)["media"]
    if entry and entry[0]["errors"]:
        for err in entry[0]["errors"]:
            print(ui.red(f"  {err}"))


def _print_collect_report(report):
    if report.get("staged"):
        for item in report["staged"]:
            print(ui.yellow(
                f"Large deletion detected in {item['file']} "
                f"(~{item['removed_percent']}% of the file). "
            ))
        print(ui.yellow(
            "Snapshot NOT collected. If intentional, run 'collect' to "
            "confirm; if accidental, restore the text and it will collect "
            "normally."
        ))
        return
    if report.get("unchanged"):
        print("No changes since the last collected revision.")
        return

    print(f"Collected revision v{report['version_no']} ({report['checksum'][:12]}).")
    if report.get("new_files"):
        print(ui.yellow("New chapter file(s) observed: "
                        + ", ".join(report["new_files"])))
    for pair in report.get("renamed", []):
        print(f"Renamed chapter observed: {pair['from']} → {pair['to']} "
              + ui.dim("(its records follow it)"))
    for item in report.get("renamed_left", []):
        print(ui.yellow(f"  left under the old name: {item}"))
    for name in report.get("renamed_tabs", []):
        print(ui.dim(f"  {name}: its Doc tab keeps the old title until "
                     f"'authorlm doc push {name}' retitles it."))
    print(f"Detected {len(report['transitions'])} editorial transition(s).")
    for transition in report["transitions"][:10]:
        print(f"  • [{transition['kind']}] {transition['location']}: {transition['summary']}")
    if len(report["transitions"]) > 10:
        print(f"  … and {len(report['transitions']) - 10} more.")
    if report["attached_to_episode"]:
        print("Attached transitions to the current episode.")
    else:
        print("note: no active session — transitions recorded outside any episode.")
    for node in report["realized"]:
        print(f"Concept realized: '{node['name']}' (in {node['introduced_in']}).")
    for move in report["repointed"]:
        print(ui.dim(
            f"Primary location of '{move['name']}' moved: {move['old']} → "
            f"{move['new']} (its introducing text was removed)."
        ))
    if report["vanished"]:
        names = ", ".join(f"'{n}'" for n in report["vanished"])
        print(ui.yellow(
            f"Concept(s) {names} no longer appear anywhere in the text — "
            "decide their fate: proposal review (retire, or keep as placeholder)."
        ))
    if report.get("hypotheses_dropped"):
        names = ", ".join(f"'{n}'" for n in report["hypotheses_dropped"])
        print(ui.dim(
            f"Dropped unconfirmed hypothesis(es) whose text vanished: "
            f"{names} (never ratified — no verdict needed)."))
    for stale in report.get("suggestions_stale", []):
        print(ui.dim(f"Suggestion now moot (marked stale): "
                     f"{stale['suggestion']}"))
    if report.get("summaries_deprecated"):
        print(ui.dim(
            "Essay summary(ies) deprecated (file left the toc; kept, "
            "not deleted): " + ", ".join(report["summaries_deprecated"])))
    for v in report.get("verse", []) or []:
        if v.get("warning"):
            print(ui.yellow("Verse: " + v["warning"]))
    if report.get("illustrations"):
        ill = report["illustrations"]
        if ill.get("unrendered"):
            print(ui.yellow(
                f"New illustrations found ({len(ill['unrendered'])} "
                "unrendered):"))
            for slot in ill["unrendered"]:
                print(f"  • {slot['file']}:{slot['line']}  "
                      f"[Illustration: {slot['prompt']}]")
        if ill.get("orphaned"):
            print(ui.dim(
                "Orphaned illustration file(s) — no tag matches their "
                "prompt any more: " + ", ".join(ill["orphaned"])))
        if ill.get("malformed_refs"):
            print(ui.yellow(
                f"{len(ill['malformed_refs'])} illustration tag(s) carry "
                "a malformed ⇢ ref (arrow present but not a valid "
                "'name.md' reference) — read as plain inline text for "
                "now; fix the ref or delete it:"))
            for slot in ill["malformed_refs"]:
                print(f"  • {slot['file']}:{slot['line']}  "
                      f"[Illustration: {slot['prompt']}]")
        for fix in ill.get("excerpt_fixes", []):
            if fix.get("missing"):
                print(ui.yellow(
                    f"Illustration ref without a file: {fix['file']} "
                    f"⇢ {fix['ref']} — restore the .md or delete the ref."))
            elif fix.get("discarded_edit"):
                print(ui.yellow(
                    f"Excerpt edit discarded in {fix['file']}: the tag "
                    f"mirrors {fix['ref']} — edit that file instead."))
            elif "embed_synced" in fix:
                verb = "updated" if fix["embed_synced"] else "cleared"
                print(ui.dim(f"Preview embed {verb} in "
                             f"_illustrations/prompts/{fix['ref']}."))
            else:
                print(ui.dim(f"Excerpt refreshed in {fix['file']} "
                             f"(⇢ {fix['ref']})."))
        for offer in ill.get("externalize_offers", []):
            print(ui.dim(
                f"Externalize offer: {offer['file']}:{offer['line']} "
                f"«{offer['prompt']}…» is {offer['reason']} — "
                "'illus externalize <fragment>' moves it to a prompts "
                "file (renders survive)."))
    if report.get("directives"):
        _print_open_directives(report["directives"])
    if report.get("media_keys"):
        for row in report["media_keys"]:
            what = ("key minted" if row.get("minted") else
                    "spec file missing" if row.get("missing") else
                    f"its text moved to {row['to']} — draft it anew"
                    if row.get("moved") else
                    "excerpt refreshed (an excerpt edit does not hold — edit "
                    "the spec file)")
            print(ui.dim(f"Clip {row['key']} ({row['file']}:{row['line']}): "
                         f"{what}."))
    if report.get("media"):
        _print_media_not_ready(report["media"])
    if report["extract_hint"]:
        print(ui.dim(f"{report['new_paragraphs']} new/rewritten paragraph(s) — mine them "
                     "for new concepts with 'extract'."))
    gaps_before, gaps_after = report["gaps_before"], report["gaps_after"]
    if gaps_before or gaps_after:
        line = f"Prerequisite gaps: {len(gaps_before)} → {len(gaps_after)}"
        notes = []
        if report["gaps_resolved"]:
            notes.append("resolved: " + "; ".join(
                f"'{g['first']}' before '{g['second']}'" for g in report["gaps_resolved"]))
        if report["gaps_new"]:
            notes.append("new: " + "; ".join(
                f"'{g['second']}' needs '{g['first']}'" for g in report["gaps_new"]))
        if notes:
            line += "  (" + " · ".join(notes) + ")"
        print(ui.green(line) if len(gaps_after) < len(gaps_before) else ui.dim(line))


def _input_prefilled(prompt: str, initial: str) -> str:
    """input() with the line pre-filled for in-place editing — revising
    a description must not require retyping (or copy-pasting text the
    terminal has wrapped). Falls back to plain input() where readline
    is unavailable."""
    try:
        import readline
    except ImportError:
        return input(prompt)

    def hook():
        readline.insert_text(initial)
        readline.redisplay()

    readline.set_startup_hook(hook)
    try:
        return input(prompt)
    finally:
        readline.set_startup_hook(None)


def _directive_pairs_from_json(kind: str, file: str, path: str) -> list:
    """`--from-json PATH`: [{tag, text, footnote?}] → apply's
    (tag, text, footnote) triples, checked the way --tag/--text are. A
    suggestion entry may instead carry {tag, decline: true, reason}."""
    import json as _json

    fix = f"authorlm {kind} apply {file} --from-json {path}"
    shape = ("{tag, text | decline+reason}" if kind == "suggestion"
             else "{tag, text, footnote?}")
    try:
        entries = _json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as err:
        sys.exit(f"error: cannot read {path} as JSON ({err}). Write a list "
                 f"of {shape}, then {fix}")
    if not isinstance(entries, list) or not entries:
        sys.exit(f"error: {path} must hold a non-empty JSON list of "
                 f"{shape}. {fix}")
    pairs = []
    for i, entry in enumerate(entries, 1):
        if not isinstance(entry, dict) or entry.get("tag") in (None, ""):
            sys.exit(f"error: entry {i} of {path} needs a tag. Fix it, "
                     f"then {fix}")
        if kind == "suggestion" and entry.get("decline"):
            reason = entry.get("reason")
            if not isinstance(reason, str) or not reason.strip():
                sys.exit(f"error: entry {i} of {path} declines without a "
                         f"reason. Fix it, then {fix}")
            pairs.append({"tag": str(entry["tag"]), "decline": True,
                          "reason": reason})
            continue
        if (not isinstance(entry.get("text"), str)
                or not entry["text"].strip()):
            sys.exit(f"error: entry {i} of {path} needs a tag and a "
                     f"non-empty text. Fix it, then {fix}")
        pairs.append((str(entry["tag"]), entry["text"],
                      entry.get("footnote") or None))
    return pairs


def cmd_directive(args):
    """`footnote|explain|suggestion list|apply|resolve` — the inline
    directives' verbs (docs/footnote-directive-design.md §5/§8,
    docs/explain-directive-design.md,
    docs/suggestion-directive-design.md). Drafting is chat. `apply` lands
    the agreed text directly when the file is local, or writes it into
    the Doc tab as <<tag>>{{new}} forms when the file is checked out —
    local stays pristine — and `resolve` finishes that road. A
    suggestion may be declined on apply (`--decline TAG=REASON`)."""
    from pathlib import Path

    from . import directive_tags
    from . import directives as dv

    kind = args.command
    db = _open_db(args)
    manuscript = _manuscript(db, args)
    root = Path(manuscript["path"])
    if args.action == "list":
        rows = directive_tags.open_report(root, (kind,),
                                          [args.file] if args.file else None)
        out = dv.pending(db, manuscript["id"], kind, args.file or None)
        if not rows and not out:
            print(f"No open [{kind.title()}: …] tags.")
            return
        _print_open_directives(rows)
        by_file: dict[str, int] = {}
        for t in out:
            by_file[t["file"]] = by_file.get(t["file"], 0) + 1
        for file, n in by_file.items():
            print(ui.cyan(f"{file}: {n} {kind} form(s) out in the Doc tab — "
                          f"'{kind} resolve {file}' when the author has "
                          "ruled there."))
        return
    if args.action not in ("apply", "resolve"):
        sys.exit(f"usage: {kind} list|apply|resolve [file]")
    if not args.file:
        sys.exit(f"usage: {kind} {args.action} <file>"
                 + (" --tag N --text '…' [--tag N --text '…']…"
                    if args.action == "apply" else ""))
    config = _load_config(args)

    def _services():
        from . import gdocs as _gd

        return (_gd.get_service(config, args.workspace, interactive=True),
                _gd.get_docs_service(config, args.workspace, interactive=True))

    try:
        declines = getattr(args, "decline", None) or []
        if args.action == "apply" and getattr(args, "from_json", None):
            if args.tag or args.text or args.footnote or declines:
                sys.exit(f"error: --from-json replaces --tag/--text/"
                         f"--footnote/--decline; give one or the other. "
                         f"authorlm {kind} apply {args.file} --from-json "
                         f"{args.from_json}")
            pairs = _directive_pairs_from_json(kind, args.file,
                                               args.from_json)
            result = dv.apply(db, manuscript, config, kind, args.file,
                              pairs, services=_services)
        elif args.action == "apply":
            tags, texts = args.tag or [], args.text or []
            if declines and kind != "suggestion":
                sys.exit(f"{kind} apply: --decline is a suggestion verb — "
                         f"a declined [{kind.title()}:] draft simply stays "
                         "open")
            if len(tags) != len(texts) or not (tags or declines):
                sys.exit(f"{kind} apply: give one --text for every --tag "
                         f"({len(tags)} --tag, {len(texts)} --text)"
                         + (" or a --decline TAG=REASON"
                            if kind == "suggestion" else ""))
            declined = []
            for spec in declines:
                handle, sep, reason = spec.partition("=")
                if not sep or not handle.strip() or not reason.strip():
                    sys.exit(f"{kind} apply: --decline takes TAG=REASON — "
                             "the tag's ordinal or a gist excerpt, and why "
                             "the suggestion was not taken")
                declined.append({"tag": handle.strip(), "decline": True,
                                 "reason": reason.strip()})
            notes: dict[str, str] = {}
            for spec in args.footnote or []:
                handle, sep, note = spec.partition("=")
                if not sep or not handle.strip():
                    sys.exit(f"{kind} apply: --footnote takes TAG=TEXT, "
                             f"where TAG is one of the --tag handles")
                notes[handle.strip()] = note
            unknown = set(notes) - {str(t).strip() for t in tags}
            if unknown:
                sys.exit(f"{kind} apply: --footnote names a tag not given "
                         f"as --tag: {', '.join(sorted(unknown))}")
            pairs = [(t, x, notes.get(str(t).strip())) for t, x in zip(tags, texts)]
            result = dv.apply(db, manuscript, config, kind, args.file,
                              pairs + declined, services=_services)
        else:
            result = dv.resolve(db, manuscript, config, kind, args.file,
                                services=_services)
    except (LookupError, ValueError) as err:
        sys.exit(f"error: {err}")
    if args.action == "resolve":
        print(ui.green(f"resolved {args.file}: {result['forms']} form(s) read "
                       f"back — {result['accepted']} landed, "
                       f"{result['declined']} declined (tag left open)"))
        for d in result["diffs"]:
            print(ui.dim(f"  «{d['proposal'][:60]}» → «{d['final'][:60]}»"))
        print(ui.dim(f"  Collected as v{result['version_no']} (no episode)."))
        if result["url"]:
            print(f"Pushed {args.file} → tab {ui.dim(ui.link(result['url']))}")
        for w in result["warnings"]:
            print(ui.yellow(f"warning: {w}"))
        return
    for row in result["landed"]:
        head = (f"[^{row['label']}]" if row["label"]
                else f"[{kind.title()}: {row['gist']}]")
        verb = "Landed" if result["mode"] == "applied" else "Staged"
        if row.get("declined"):
            verb = "Declined" if result["mode"] == "applied" else "Staged decline of"
        print(ui.green(f"{verb} {args.file}:{row['line']}  {head}"))
        if row.get("declined"):
            print(ui.dim("    tag removed, paragraph kept — " + row["reason"]))
        else:
            print(ui.dim("    " + row["text"].replace("\n", "\n    ")))
        if row.get("footnote"):
            print(ui.dim(f"    [^{row['label']}]: " + row["footnote"]))
    for gist, why in result["failed"]:
        print(ui.yellow(f"Not written: [{kind.title()}: {gist}] — {why}"))
    if result["mode"] == "applied":
        print(ui.dim(f"  Collected as v{result['version_no']} (no episode); "
                     f"{len(result['landed'])} evidence row(s). 'doc push' "
                     "carries it to the Doc when you next push."))
    else:
        print(f"Forms written to the tab {ui.dim(ui.link(result['url']))} — "
              f"local file untouched. Edit or accept in the Doc, then "
              f"'{kind} resolve {args.file}'.")


def _revise_rulings(db, manuscript, file, origin, service, docs_service):
    """The rulings `revise resolve` lands with, or exit naming the forms
    with none. A form is ruled when the Merge forms page holds a ruling on
    it, or when the author changed its green half in the tab (an edit, or
    emptied: a decline). A form still in the tab exactly as staged, with no
    page ruling, is open, and an open form is never landed as accepted
    (owner: "A form without an accept or a decline that's open should not
    be considered accepted."); nothing lands until each is ruled. A form
    whose tab text moved after its page ruling stops too, as Merge does."""
    from . import forms_page
    from . import gdocs as _gd

    rel = api._resolve_relpath(manuscript, file)
    threads = api._external_threads(db, manuscript["id"], rel,
                                    (origin or "").strip())
    if not threads:
        return None
    view = _gd.doc_three_way(db, manuscript, rel, service, docs_service)
    pairs = api.pair_external_forms(
        view.get("tab") or "", threads,
        api.foreign_records(db, manuscript["id"], rel, threads))
    rulings, open_forms, moved = {}, [], []
    for t in threads:
        if t["id"] not in pairs:
            continue
        ruling = forms_page.ruling_of(t)
        if ruling:
            if pairs[t["id"]]["new"] != ruling["seen"]:
                moved.append(t)
            else:
                rulings[t["id"]] = forms_page._landing_text(ruling)
        elif pairs[t["id"]]["new"] == t["proposed_new"]:
            open_forms.append(t)

    def names(ts):
        return "; ".join("«" + (t.get("proposed_old") or t["proposed_new"])[:60]
                         + "»" for t in ts)

    if open_forms:
        sys.exit(f"error: {len(open_forms)} form(s) in {rel} have no ruling "
                 f"yet: {names(open_forms)}. Nothing was landed. Rule on each "
                 f"on the Merge forms page or in the tab, then resolve again.")
    if moved:
        sys.exit(f"error: {len(moved)} form(s) in {rel} read differently in "
                 f"the Doc than when they were ruled on the Merge forms page: "
                 f"{names(moved)}. Nothing was landed. Rule on them again.")
    return rulings or None


def _print_reconcile(report: dict, quiet_when_clean: bool = False) -> None:
    """A `gdocs.reconcile_forms` report, one line per finding."""
    from . import gdocs as _gd

    if report["clean"] and quiet_when_clean:
        return
    for line in _gd.reconcile_lines(report):
        print(line if report["clean"] else ui.yellow(line))


def _reconcile_quietly(db, manuscript, file, service, docs_service,
                       origin=None, quiet_when_clean=False) -> None:
    """Reconcile one file after a verb and print the report; a failure to
    read it is said, never raised (the verb itself already happened)."""
    try:
        report = api.reconcile_revisions(db, manuscript, file, service,
                                         docs_service, origin=origin)
    except Exception as err:  # noqa: BLE001 — a report, not the verb
        print(ui.yellow(f"warning: could not reconcile {file}'s forms "
                        f"({err})"))
        return
    _print_reconcile(report, quiet_when_clean)


def _reconcile_after_pull(db, manuscript, name, service,
                          docs_service) -> None:
    """After `doc pull`: each pulled file that has open form records,
    reconciled (`gdocs.reconcile_forms`); only what is out of step is
    printed. The export is the one the pull just read (kept per Doc
    revision), so this costs no new export."""
    from . import gdocs as _gd

    files = sorted({r["file"] for r in db.all(
        "SELECT DISTINCT file FROM doc_threads WHERE manuscript_id = ? AND "
        f"state IN ({','.join('?' * len(_gd.FORM_RECORD_STATES))})",
        (manuscript["id"], *_gd.FORM_RECORD_STATES)) if r["file"]})
    if name:
        try:
            only = _gd._resolve(_gd.manuscript_bridge(manuscript), name)[0]
        except LookupError:
            return
        files = [f for f in files if f == only]
    for rel in files:
        if not (_gd.doc_status(db, manuscript).get(rel) or {}).get("tab_id"):
            continue
        _reconcile_quietly(db, manuscript, rel, service, docs_service,
                           quiet_when_clean=True)


def cmd_revise(args):
    """`revise stage|resolve|reconcile|withdraw` — thin wrappers over
    api.stage_revisions, api.resolve_revisions, api.reconcile_revisions
    and api.withdraw_revisions (docs/outside-caller-design.md)."""
    import json as _json

    from . import gdocs as _gd

    db = _open_db(args)
    manuscript = _manuscript(db, args)
    config = _load_config(args)
    revisions = None
    if args.action in ("stage", "resolve", "withdraw") and not args.origin:
        sys.exit(f"error: revise {args.action} names the caller: --origin "
                 "NAME")
    if args.ids and args.action != "withdraw":
        sys.exit("error: --id is for revise withdraw")
    if args.action == "stage":
        payload = _stdin_text()
        if not payload:
            sys.exit("error: revise stage reads the revisions from stdin. "
                     f"authorlm revise stage {args.file} --origin "
                     f"{args.origin} < revisions.json")
        try:
            revisions = _json.loads(payload)
        except ValueError as err:
            sys.exit(f"error: stdin is not JSON ({err}). authorlm revise "
                     f"stage {args.file} --origin {args.origin} < "
                     "revisions.json")
        if not isinstance(revisions, list):
            sys.exit("error: stdin must be a JSON list of {old, new, note, "
                     "after?, cut?}. authorlm revise stage "
                     f"{args.file} --origin {args.origin} < revisions.json")
    try:
        service = _gd.get_service(config, args.workspace, interactive=False)
        docs_service = _gd.get_docs_service(config, args.workspace,
                                            interactive=False)
    except ValueError as err:
        sys.exit(f"error: {err}")
    try:
        if args.action == "reconcile":
            report = api.reconcile_revisions(db, manuscript, args.file,
                                             service, docs_service,
                                             origin=args.origin)
            if args.json:
                print(_json.dumps(report, indent=2, ensure_ascii=False))
            else:
                _print_reconcile(report)
            return
        if args.action == "withdraw":
            gone = api.withdraw_revisions(db, manuscript, args.file,
                                          args.origin, service, docs_service,
                                          ids=args.ids)
            print(f"{len(gone)} {args.origin} form(s) withdrawn from "
                  f"{args.file}, each with its record; the file is "
                  f"untouched.")
            for g in gone:
                print(ui.dim(f"  {g['id']}: «{(g['old'] or g['new'])[:60]}»"))
            return
        if args.action == "stage":
            result = api.stage_revisions(db, manuscript, args.file,
                                         revisions, args.origin, service,
                                         docs_service, config=config)
        else:
            rulings = _revise_rulings(db, manuscript, args.file,
                                      args.origin, service, docs_service)
            result = api.resolve_revisions(db, manuscript, args.file,
                                           args.origin, service,
                                           docs_service, config=config,
                                           rulings=rulings)
    except (LookupError, ValueError) as err:
        sys.exit(f"error: {err}")
    if args.json:
        if args.action == "stage":
            result["failed"] = [{"revision": revision, "reason": reason}
                                for revision, reason in result["failed"]]
        print(_json.dumps(result, ensure_ascii=False))
        return
    if args.action == "stage":
        print(f"{result['file']}: {len(result['written'])} staged, "
              f"{len(result['failed'])} failed (origin {result['origin']}).")
        for revision, reason in result["failed"]:
            old = (revision.get("old") if isinstance(revision, dict)
                   else str(revision)) or "(addition)"
            print(ui.yellow(f"  failed: «{old[:60]}» — {reason}"))
        for w in result.get("warnings") or []:
            print(ui.yellow(f"warning: {w}"))
        if result["written"]:
            if result.get("in_place"):
                print("Marked beside the tab's open forms, which were left "
                      "as they are.")
            print(f"Forms in the tab {ui.dim(ui.link(result['url'] or ''))}"
                  f" — the author rules there, then 'revise resolve "
                  f"{result['file']} --origin {result['origin']}'.")
        _reconcile_quietly(db, manuscript, result["file"], service,
                           docs_service)
        return
    print(f"{result['file']}: {result['accepted']} accepted, "
          f"{result['modified']} modified, {result['declined']} declined"
          + (f"; collected as v{result['version_no']}"
             if result.get("version_no") else "")
          + (f" (tab state: {result['state']})"
             if result.get("state") not in (None, "unchanged") else "")
          + ".")
    for w in result.get("warnings") or []:
        print(ui.yellow(f"warning: {w}"))
    if result.get("state") not in ("missing",):
        _reconcile_quietly(db, manuscript, result["file"], service,
                           docs_service)


def cmd_illus(args):
    from pathlib import Path

    from . import illus

    db = _open_db(args)
    manuscript = _manuscript(db, args)
    root = Path(manuscript["path"])

    def resolve_slot(required=True):
        if not args.name:
            if required:
                raise SystemExit("name a slot by a fragment of its prompt")
            return None
        matches = illus.find_slot(root, args.name)
        if not matches:
            raise SystemExit(f"no illustration tag matches '{args.name}'")
        if len(matches) > 1:
            for m in matches:
                print(f"  {m['file']}:{m['line']}  [Illustration: {m['prompt']}]")
            raise SystemExit(f"'{args.name}' is ambiguous — narrow the fragment")
        return matches[0]

    if args.action == "scan":
        _ensure_session(db, manuscript)
        from . import placement
        from .llm import LLMClient as _LLM

        report = placement.scan(db, manuscript, _LLM(_load_config(args)),
                                files=[args.name] if args.name else None)
        print(f"Scanned {len(report['files'])} chapter(s) "
              f"({report['calls']} spot-finder call(s)).")
        if report.get("prompt_files"):
            print(ui.dim("Prompts: " + ", ".join(report["prompt_files"])))
        if report.get("skipped_at_budget"):
            print(ui.dim("At pacing budget (not scanned): "
                         + ", ".join(report["skipped_at_budget"])))
        if report["dropped_unverifiable"]:
            print(ui.dim(f"{report['dropped_unverifiable']} proposal(s) "
                         "dropped — unverifiable anchor or past budget."))
        arb = report.get("arbitration") or {}
        for item in arb.get("arbiter_cut", []):
            print(ui.dim(f"arbiter cut {item['id']}: {item['reason']}"))
        if arb.get("guard_cut"):
            print(ui.dim(f"guard cut {len(arb['guard_cut'])} proposal(s) "
                         "on illustration-excluded files."))
        remaining = arb.get("open", len(report["staged"]))
        if not report["staged"]:
            print("Nothing new staged.")
        else:
            print(ui.yellow(f"{len(report['staged'])} staged, {remaining} "
                            "open after arbitration — review with: "
                            "illus triage"))
        return

    if args.action == "triage":
        from . import placement
        from .llm import LLMClient as _LLM

        for row in placement.sweep_stale(db, manuscript):
            print(ui.dim(f"stale (anchor changed): {row['file']} — "
                         f"{row['description'][:60]}"))
        rows = placement.open_proposals(db, manuscript["id"])
        verdicts: dict[int, tuple[str, str | None]] = {}
        for pair in (args.revise or []):
            verdicts[int(pair[0])] = ("accept", pair[1])
        for n in (args.reject or []):
            verdicts[n] = ("reject", None)
        for n in (args.accept or []):
            verdicts.setdefault(n, ("accept", None))
        if args.accept_all_except is not None:
            excepted = set(args.accept_all_except)
            for i in range(1, len(rows) + 1):
                if i not in excepted:
                    verdicts.setdefault(i, ("accept", None))
        if not verdicts and rows and ui.is_tty():
            # The interactive walk — the same one-by-one triage the
            # concept graph taught the author's hands.
            import textwrap

            llm = _LLM(_load_config(args))
            print(f"{len(rows)} open placement proposal(s).")
            print(ui.dim("Keys: [k]eep (accept)  [v] revise the "
                         "description  [r]eject (asks your reason — "
                         "recorded verbatim)  [s]kip (or Enter)  "
                         "[x] quit"))

            def block(text, dim=False):
                wrapped = ui.wrap(text)
                print(ui.dim(wrapped) if dim else wrapped)

            quit_walk = False
            # Verdicts record instantly (no LLM in the loop); the
            # distiller runs ONCE over the whole batch at the end.
            explanations: list[tuple[str, str]] = []
            for index, row in enumerate(rows, 1):
                if quit_walk:
                    break
                kind = ("revision of existing tag" if row["revises"]
                        else "new placement")
                print(f"{ui.dim(f'[{index}/{len(rows)}]')} "
                      f"{ui.bold(row['file'])} — {kind}")
                block(f"after: «{row['anchor']}»", dim=True)
                block(f"[Illustration: {row['description']}]")
                block(f"criterion {row['criterion']} — {row['rationale']}",
                      dim=True)
                while True:
                    try:
                        choice = input("> ").strip().lower()
                    except EOFError:
                        choice = "x"
                    try:
                        if choice in ("k", "keep", "accept"):
                            placement.decide(db, manuscript, row["id"],
                                             "accept", llm=None)
                            print("  " + ui.green("accepted")
                                  + ui.dim(f" → tag written into {row['file']}"))
                            break
                        if choice in ("v", "revise"):
                            new_desc = _input_prefilled(
                                "  new description> ",
                                row["description"]).strip()
                            if not new_desc:
                                continue
                            placement.decide(
                                db, manuscript, row["id"], "accept",
                                revised_description=new_desc, llm=None)
                            explanations.append((row["file"], (
                                f"description revised: "
                                f"«{row['description']}» became "
                                f"«{new_desc}»")))
                            print("  " + ui.green("accepted (modified)")
                                  + ui.dim(" — the diff is evidence"))
                            break
                        if choice in ("r", "reject"):
                            why = ui.input_text(
                                "  reason (verbatim evidence; "
                                "Enter for none)> ").strip() or None
                            placement.decide(db, manuscript, row["id"],
                                             "reject", reason=why,
                                             llm=None)
                            if why:
                                explanations.append(
                                    (row["file"], f"rejected: {why}"))
                            print("  " + ui.yellow("rejected"))
                            break
                    except (LookupError, ValueError) as err:
                        print(ui.yellow(f"  {err}"))
                        break
                    if choice in ("s", "", "skip"):
                        print("  " + ui.dim("skipped"))
                        break
                    if choice in ("x", "quit"):
                        quit_walk = True
                        break
                    print(ui.dim("  ? use k / v / r / s / x"))
            if explanations:
                print(ui.dim(f"Distilling {len(explanations)} "
                             "explanation(s) for reusable patterns…"))
                candidate = placement.distill_batch(
                    db, manuscript, explanations, llm)
                if candidate:
                    print(ui.yellow(
                        "Pattern candidate proposed for your review: "
                        + ui.shorten(candidate.get("statement", ""), 70)))
            print("Done. Accepted tags are in the local files — collect, "
                  "push, and render follow (no prompting needed).")
            return

        if not verdicts:
            if not rows:
                print("No open placement proposals. Stage some with: "
                      "illus scan")
                return
            for i, row in enumerate(rows, 1):
                kind = ("revision of existing tag" if row["revises"]
                        else "new placement")
                why = f"criterion {row['criterion']} — {row['rationale']}"
                print(f"{ui.cyan(f'{i}.')} {ui.bold(row['file'])}"
                      + ui.dim(f" — {kind}") + "\n"
                      + ui.dim(f"   after: «{row['anchor'][:90]}»") + "\n"
                      f"   [Illustration: {row['description']}]\n"
                      f"   {ui.dim(why)}")
            print("\nVerdicts: illus triage --accept-all-except N… | "
                  "--accept N… | --revise N \"desc\" | --reject N --reason …")
            return
        batch: list[tuple[str, str]] = []
        for n in sorted(verdicts):
            if not 1 <= n <= len(rows):
                print(ui.yellow(f"no proposal numbered {n} — skipped"))
                continue
            verdict, revised = verdicts[n]
            row = rows[n - 1]
            try:
                result = placement.decide(
                    db, manuscript, row["id"], verdict,
                    revised_description=revised, reason=args.reason,
                    llm=None)
            except (LookupError, ValueError) as err:
                print(ui.yellow(f"{n}. {err}"))
                continue
            if result.get("modified"):
                batch.append((row["file"],
                              f"description revised to «{revised}»"))
            elif verdict == "reject" and args.reason:
                batch.append((row["file"], f"rejected: {args.reason}"))
            note = (" (modified — diff recorded as evidence)"
                    if result.get("modified") else "")
            print(f"{n}. {result['state']}: {row['file']}{note}")
        if batch:
            candidate = placement.distill_batch(
                db, manuscript, batch, _LLM(_load_config(args)))
            if candidate:
                print(ui.yellow(
                    "Pattern candidate proposed for your review: "
                    + ui.shorten(candidate.get("statement", ""), 70)))
        print("Accepted tags are in the local files — collect, push, and "
              "render follow (skill: no prompting needed).")
        return

    if args.action == "prompt":
        slot = resolve_slot()
        assembled = illus.effective_prompt(db, manuscript, slot)
        print(f"# {assembled['file']}:{assembled['line']}  "
              f"desc {assembled['desc_hash']}  "
              f"style {assembled['style_hash']}")
        if assembled["caption"]:
            print(f"# caption (export only, not sent to the model): "
                  f"{assembled['caption']}")
        for i, ref in enumerate(assembled["references"], 1):
            print(f"# image {i}: {ref['role']} {ref['slug']} → "
                  f"{illus.ILLUS_DIR}/{ref['name']}")
        for err in assembled["reference_errors"]:
            print(ui.yellow(f"# unresolved: {err}"))
        pin = illus.load_pin(root)
        if pin:
            print(f"# model: {pin['model']}"
                  + (f"  size: {pin['image_size']}" if pin["image_size"]
                     else "") + "  (the manuscript's pin)")
        print(assembled["composed"])
        return

    if args.action == "pin":
        config = _load_config(args)
        existed = illus.pin_path(root).exists()
        current = illus.ensure_pin(root, config)
        if args.model or args.size is not None:
            illus.write_pin(root, args.model or current["model"],
                            args.size if args.size is not None
                            else current["image_size"])
            current = illus.load_pin(root)
            verb = "Pinned"
        else:
            verb = "Pin" if existed else "Stamped"
        print(f"{verb} {manuscript['name']}: model {current['model']}, size "
              f"{current['image_size'] or '(model default)'} → "
              f"{illus.pin_path(root)}")
        if not existed:
            print(ui.dim("Stamped from config.toml [illustrations]; the "
                         "global setting no longer reaches this manuscript. "
                         "Change it here with 'illus pin --model … --size …'."))
        return

    if args.action == "show":
        if not args.name:
            raise SystemExit("usage: authorlm illus show <prompt-fragment>")
        rows = [r for r in illus.slot_status(db, manuscript)
                if args.name.lower() in (r.get("prompt") or "").lower()
                or args.name in f"{r['file']}:{r['line']}"]
        if not rows:
            raise SystemExit(f"error: no illustration slot matches "
                             f"'{args.name}' ('illus list' shows them).")
        for r in rows:
            print(ui.bold(f"{r['file']}:{r['line']}  [{r['state']}]"))
            print(f"  prompt: {r.get('prompt', '')}")
            if r.get("caption"):
                print(f"  caption: {r['caption']}")
            for key in ("candidates", "embedded", "desc_hash", "style_hash"):
                if r.get(key):
                    print(ui.dim(f"  {key}: {r[key]}"))
            print(ui.dim("\n  → 'illus prompt <fragment>' for the exact "
                         "composed prompt a render would send."))
        return

    if args.action == "list":
        rows = illus.slot_status(db, manuscript)
        if not rows:
            print("No illustration slots. Declare one in prose: "
                  "[Illustration: prompt | caption: optional caption]")
            return
        for r in rows:
            head = f"{r['file']}:{r['line']}  [{r['state']}]"
            if r["candidates"]:
                head += f"  {r['candidates']} candidate(s)"
            if r["embedded"]:
                head += f"  → {r['embedded']}"
            print(head)
            print(f"    [Illustration: {r['prompt']}"
                  + (f" | caption: {r['caption']}" if r["caption"] else "")
                  + "]")
        stale = [r for r in rows if r["state"] == "stale-style"]
        if stale:
            print(ui.dim(
                f"{len(stale)} slot(s) predate the current illustration law — "
                "'illus render <fragment>' for a fresh take, or "
                "'illus render <fragment> --from N' to evolve the image "
                "you approved."))
        cast_stale = [r for r in rows if r["state"] == "stale-cast"]
        if cast_stale:
            print(ui.yellow(
                f"{len(cast_stale)} slot(s) were rendered against cast plates "
                "that have since been re-picked (or before their cast was "
                "named): 'illus render <fragment>' redraws them against the "
                "current picks."))
        off = [r for r in rows if r.get("off_model")]
        if off:
            print(ui.yellow(
                f"{len(off)} slot(s) stand on an OFF-MODEL plate (rendered "
                "on a model other than the manuscript's pin): "
                + ", ".join(f"{r['file']}:{r['line']}" for r in off)))
        problems = illus.slot_report(root).get("cast_problems") or []
        if problems:
            print(ui.yellow(f"{len(problems)} cast problem(s):"))
            for line in problems:
                print(ui.yellow(f"  • {line}"))
        moved = [r for r in rows if r["state"] == "stale-desc"]
        if moved:
            print(ui.dim(
                f"{len(moved)} slot(s) hold art made for a description you "
                "have since rewritten. The art is KEPT — the key holds it "
                "— so this is a note, not a loss: 'illus render <fragment> "
                "--from N' redraws it against the new words."))
        return

    if args.action == "rerender":
        _ensure_session(db, manuscript)
        # One verb for the revise cycle (ratified 2026-08-10): collect
        # the description edit, render, pin the fresh candidate, prune
        # the orphans, push the owning tab — the five-command loop that
        # every illustration iteration otherwise walks by hand.
        if not args.name:
            raise SystemExit("rerender needs a fragment naming one slot")
        config = _load_config(args)
        cmd_collect(args)  # the edited description becomes canonical
        slot = resolve_slot()
        result = illus.render_slot(db, manuscript, slot, config,
                                   count=args.count)
        newest = result["written"][-1]
        illus.set_embed(root / slot["file"], slot["key"], newest)
        removed = illus.prune(manuscript)
        print(f"Rendered + pinned {newest}"
              + (f"; pruned {len(removed)} orphan(s)" if removed else ""))
        if not args.local:
            from . import gdocs

            try:
                service = gdocs.get_service(config, args.workspace,
                                            interactive=False)
                docs_service = gdocs.get_docs_service(
                    config, args.workspace, interactive=False)
                res = gdocs.push_doc(db, manuscript, slot["file"],
                                     service=service,
                                     docs_service=docs_service)
                print(f"Pushed {res['relpath']} → "
                      f"{ui.dim(ui.link(res['url']))}")
            except Exception as err:  # push is a convenience, never fatal
                print(ui.yellow(f"Push skipped ({err}) — "
                                f"'doc push {slot['file']}' when ready."))
        return

    if args.action == "render":
        _ensure_session(db, manuscript)
        config = _load_config(args)
        if args.name:
            targets = [resolve_slot()]
        else:
            # The full slots, cast and prior included: a trimmed copy
            # rendered scenes text-only (it-d088feca40aa). Lines go stale
            # as each render writes, so each slot is re-found below.
            targets = list(illus.slot_report(root)["unrendered"])
            if not targets:
                print("Every declared slot is rendered — name a fragment to "
                      "re-render one.")
                return
            if args.from_n is not None:
                raise SystemExit("--from needs a single slot — name a fragment")
        rendered = failed = 0
        for slot in targets:
            try:
                # Re-read the file and find this slot where it is NOW:
                # the previous render externalized a tag and inserted an
                # embed line, so lines taken up front are stale
                # (it-6bd797b7bd4a).
                slot = illus.relocate_slot(root, slot)
            except LookupError as err:
                print(ui.yellow(f"  render failed (LookupError): {err}"))
                failed += 1
                continue
            print(f"Rendering {slot['file']}:{slot['line']} "
                  f"[Illustration: {slot['prompt'][:60]}…]"
                  if len(slot["prompt"]) > 60 else
                  f"Rendering {slot['file']}:{slot['line']} "
                  f"[Illustration: {slot['prompt']}]")
            try:
                result = illus.render_slot(db, manuscript, slot, config,
                                           from_n=args.from_n,
                                           count=args.count,
                                           model=args.model,
                                           size=args.size)
            except (RuntimeError, LookupError, OSError) as err:
                # One slot's failure (a network timeout, a server hiccup)
                # must never sink the rest of the run.
                print(ui.yellow(f"  render failed "
                                f"({type(err).__name__}): {err}"))
                failed += 1
                continue
            rendered += 1
            if result.get("references"):
                print(ui.dim("  references: "
                             + ", ".join(result["references"])))
            if result.get("off_model"):
                print(ui.yellow(
                    f"  OFF-MODEL: rendered on {result['model']}; the "
                    f"manuscript's pin is {result['pinned_model']} — the "
                    "plate is marked so in its metadata and in 'illus list'."))
            for name in result["written"]:
                print(f"  wrote _illustrations/{name}")
            if not result["had_embed"]:
                print(f"  embedded → {result['embedded']}")
            else:
                print(ui.dim(
                    f"  embed kept at {result['embedded']} — "
                    "'illus pick' to switch"))
        if len(targets) > 1 or failed:
            line = f"Rendered {rendered} of {len(targets)} slot(s)."
            if failed:
                line += (f" {failed} failed — they stay unrendered; "
                         "re-run 'illus render' to retry just those.")
            print(ui.yellow(line) if failed else line)
        return

    if args.action == "import":
        if not args.candidate:
            raise SystemExit("usage: authorlm illus import '<fragment>' "
                             "<image.png>")
        slot = resolve_slot()
        if args.caption:
            slot = {**slot, "caption": args.caption}
        try:
            result = illus.import_image(db, manuscript, slot, args.candidate)
        except (ValueError, OSError) as err:
            raise SystemExit(f"error: {err}")
        print(f"Imported {result['source']} → "
              f"_illustrations/{result['name']}")
        if result["ref"] != slot.get("ref"):
            print(ui.dim(f"  slot externalized first → "
                         f"_illustrations/prompts/{result['ref']} — the "
                         f"first image mints a slot's key, and the key is "
                         f"what keeps this image attached when you "
                         f"reword the description."))
        if not result["had_embed"]:
            print(f"  embedded → {result['name']}")
        else:
            print(ui.dim(f"  embed kept at {result['embedded']} — "
                         f"'illus pick {result['n']}' to stand this one "
                         f"up instead."))
        print(ui.dim(f"  'illus render <fragment> --from {result['n']}' "
                     f"evolves it under the current illustration law."))
        return

    if args.action == "externalize":
        slot = resolve_slot()
        try:
            result = illus.externalize(root, slot)
        except (ValueError, LookupError) as err:
            raise SystemExit(f"error: {err}")
        print(f"Externalized → _illustrations/prompts/{result['ref']} "
              f"(desc_hash {result['desc_hash']} unchanged — renders "
              "survive). The inline excerpt is machine-maintained; edit "
              "the .md file from now on, or delete the ⇢ ref to go back "
              "inline.")
        return

    if args.action == "pick":
        slot = resolve_slot()
        if args.candidate is None:
            raise SystemExit("pick needs a candidate number, e.g. "
                             f"illus pick '{args.name}' 2")
        try:
            wanted = int(args.candidate)
        except ValueError:
            raise SystemExit(f"pick takes a candidate NUMBER, not "
                             f"{args.candidate!r}")
        cands = illus.slot_candidates(root, slot["key"])
        target = next((c for c in cands
                       if int(c["n"]) == wanted), None)
        if target is None:
            have = ", ".join(c["src"] + c["n"] for c in cands) or "none"
            raise SystemExit(f"no candidate {wanted:02d} "
                             f"(held: {have})")
        illus.set_embed(root / slot["file"], slot["key"], target["name"])
        # Render-side learning loop: which candidate won (and over what
        # field) is evidence for future illustration law.
        from .db import ko_fields as _ko

        ev = _ko("ev")
        ev.update(manuscript_id=manuscript["id"], episode_id=None,
                  evidence_type="illus_render", signal="picked",
                  target=(f"{slot['file']}: «{slot['prompt'][:80]}» — "
                          f"picked {target['name']} over "
                          f"{max(len(cands) - 1, 0)} other candidate(s)"),
                  supports_belief=None, weight="medium")
        db.insert("evidence", ev)
        print(f"Picked candidate {wanted:02d} — embed now "
              f"{target['name']}. Picks are pinned: renders never move them.")
        return

    if args.action == "prune":
        removed = illus.prune(manuscript)
        if not removed:
            print("Nothing to prune — every candidate is embedded and "
                  "its prompt still exists.")
        for name in removed:
            print(f"removed _illustrations/{name}")

    if args.action == "versions":
        versions = illus.list_prompt_versions(db, manuscript)
        if not versions:
            print("No illustration-prompt snapshots yet — one is taken "
                  "automatically, before the fact, the first time a "
                  "'doc pull' or session-start reconcile touches "
                  "_illustrations/prompts/.")
            return
        print(f"Illustration-prompt snapshots ({len(versions)}):")
        for v in versions:
            print(f"  v{v['version_no']:<3} {v['created_at']}  "
                  f"{v['file_count']} file(s)  source={v['source']}")
        print(ui.dim("Restore one with 'illus restore --version N' "
                     "(omit --version for the latest)."))

    if args.action == "restore":
        try:
            plan = illus.preview_restore(db, manuscript, args.version)
        except LookupError as err:
            raise SystemExit(f"error: {err}")
        label = f"v{plan['version_no']}"
        print(f"Restoring illustration prompts from snapshot {label} "
              f"(taken {plan['created_at']}, before a "
              f"{plan['source']!r} write):")
        for name in plan["files"]:
            print(f"  _illustrations/prompts/{name}")
        print(ui.yellow(
            "This OVERWRITES the current content of the file(s) above "
            f"with the {label} text. It is additive, not a wholesale "
            "revert to that moment: any prompt file created since this "
            "snapshot is left untouched."))
        result = illus.restore_prompts(db, manuscript, args.version)
        print(ui.green(f"Restored {len(result['restored'])} file(s) "
                       f"from {label}."))


def cmd_sweep(args):
    from pathlib import Path

    from . import api, hygiene, sweeps, triage_rules
    from .revisions import read_manuscript_files

    db = _open_db(args)
    manuscript = _manuscript(db, args)

    if args.action == "readiness":
        report = sweeps.readiness(db, manuscript)
        for item in report["items"]:
            mark = ui.green("✓") if item["ok"] else ui.yellow("✗")
            print(f"  {mark} {item['check']}: {item['detail']}")
        print(ui.green("READY: no publication blockers.") if report["ready"]
              else ui.yellow("NOT READY — blockers: "
                             + ", ".join(report["blocking"])))
        return

    if args.action == "ontology":
        llm = api.LLMClient(_load_config(args))
        if not llm.enabled:
            raise SystemExit("the ontology sweep needs the LLM enabled "
                             "([llm] in config.toml)")
        summary = sweeps.ontology(db, manuscript, llm, file=args.file)
        print(f"Ontology sweep over {summary['scope']}: "
              f"{summary['pairs']} (paragraph, settled-claims) pair(s) "
              f"checked, {summary['findings']} incongruence proposal(s)"
              + (f", {summary['dropped_ungrounded']} ungrounded finding(s) "
                 "dropped" if summary["dropped_ungrounded"] else "")
              + ".")
        if summary.get("note"):
            print(ui.dim(summary["note"]))
        if summary["findings"]:
            print(ui.yellow("Review them: proposal review"))
        line = llm.stats_line()
        if line:
            print(ui.dim(line))
        return

    files = read_manuscript_files(Path(manuscript["path"]))
    report = hygiene.sweep(db, manuscript, files)

    concepts = report["ungrounded_concepts"]
    edges = report["ungrounded_edges"]
    below_bar = report.get("below_bar", [])
    for stale in report["suggestions_stale"]:
        print(ui.dim(f"Suggestion now moot (marked stale): "
                     f"{stale['suggestion']}"))
    if concepts:
        print(ui.yellow(
            f"{len(concepts)} unconfirmed extracted concept(s) appear "
            "nowhere in the text (name or alias):"))
        for c in concepts:
            print(f"  • {c['name']} ({c['kind']}, {c['status']})")
    if edges:
        print(ui.yellow(
            f"{len(edges)} inferred relationship(s) have an endpoint "
            "mentioned nowhere in the text:"))
        for e in edges:
            print(f"  • {e['edge']}  (unmentioned: "
                  f"{', '.join(e['unmentioned'])})")
    if below_bar:
        print(ui.yellow(
            f"{len(below_bar)} unconfirmed extracted node(s) fail the "
            "recurrence bar (your ratified criterion: used multiple "
            "times, spread beyond one section):"))
        for c in below_bar:
            print(f"  • {c['name']} ({c['kind']}: {c['contexts']} "
                  f"context(s), {c['sections']} section(s), "
                  f"{c['files']} file(s))")
    if (not concepts and not edges and not below_bar
            and not report["suggestions_stale"]):
        print("Hygiene clean: every unconfirmed concept and inferred edge "
              "is grounded and recurrent, no pending suggestion is moot.")
        return

    if args.apply:
        plan = triage_rules.plan(db, manuscript, files)
        report_ids = {item["id"] for item in concepts + edges + below_bar}
        decisions = [item for item in plan["decisions"]
                     if item["object_id"] in report_ids]
        triage_service.apply_deterministic(db, manuscript, decisions)
        for item in decisions:
            verb = {"retire": "retired", "reject": "rejected",
                    "alias": "merged"}.get(item["action"], item["action"])
            print(f"{verb} {item['object_label']} "
                  f"({item['rule_label']})")
        for item in plan["protected"]:
            if item["object_id"] in report_ids:
                print(ui.dim(f"protected {item['object_label']} - "
                             f"{item['reason']}"))
    elif concepts or edges or below_bar:
        print(ui.dim(
            "Report only — 'sweep hygiene --apply' retires the ungrounded "
            "and below-bar concepts and rejects the ungrounded edges (or "
            "triage them individually: concept triage)."))


def _print_filter_payload(result: dict) -> None:
    """The payload, block by block, with hashes — `write draft
    --dry-run`'s shape, so a silent cache invalidator on the native path
    is findable and the author can audit what is actually sent."""
    payload = result["payload"]
    print(ui.dim(f"Prompt: {result['prompt_location']}"))
    for name, text in payload.blocks:
        print()
        print(ui.bold(f"───── block {name} — {len(text):,} chars — "
                      f"sha256 {payload.hashes[name]}"))
        print(text)
    print()
    print(ui.dim("Identical stored state gives byte-identical blocks S and "
                 "A. A hash that moved between two windows IS the cache "
                 "invalidator."))


def _print_filter_warnings(warnings) -> None:
    for line in warnings or []:
        print(ui.yellow(f"!! {line}"))


def cmd_filter(args):
    """`authorlm filter` — the filter pass (docs/filter-pass-design.md).

    A LENS reads one essay whole and reports findings; a FILTER reads one
    essay unit by unit and proposes an edit to each unit. Its output goes
    through the edit door, not the guidance queue."""
    from . import filters as flt

    db = _open_db(args)
    manuscript = _manuscript(db, args)
    config = _load_config(args)

    # Two positional shapes, one parser. `add`, `show`, `prelude` and
    # `run` are NAME-first; everything after the payload is staged is
    # FILE-first, because by then the author is talking about the essay
    # and not about the filter. The optional name stays legal on the
    # file-first verbs for the one case that needs it — two filters with
    # active runs on the same essay — so `filter resolve becker.md` and
    # `filter resolve duplicate-words becker.md` both read naturally.
    if args.action not in ("add", "show", "prelude", "run") and \
            args.file is None and args.name is not None:
        args.name, args.file = None, args.name

    try:
        if args.action == "add":
            text = _stdin_text()
            if not args.name:
                raise SystemExit("usage: authorlm filter add <name>  "
                                 "(the artifact, front matter and prompt, "
                                 "on stdin)")
            out = api.filter_add(manuscript, args.name, text or "")
            print(f"Filter '{args.name}' ratified → {out['path']}")
            print(ui.dim(f"class = {out['class']} — {out['class_help']}"))
            if out["state"]:
                print(ui.dim(f"state: {out['state']}"))
            if out.get("prelude"):
                print(ui.dim(f"prelude = {out['prelude']} — run it with "
                             f"'filter prelude {args.name} <essay.md>'; it "
                             f"proposes dictionary rows and judges no "
                             f"unit."))
            if out.get("summaries"):
                print(ui.dim("summaries = true — the payload carries "
                             "the neighbouring essays' summaries in "
                             "block A, stale ones marked and never "
                             "blocking. It is worth real tokens; do "
                             "not window a run that declares it."))
            return

        if args.action == "list":
            rows = flt.list_filters(manuscript)
            if not rows:
                print("No filters defined. Create one: authorlm filter add "
                      "<name>  (the artifact on stdin)")
                return
            for row in rows:
                if row["error"]:
                    print(ui.yellow(f"  {row['name']}: MALFORMED — "
                                    f"{row['error'].splitlines()[0]}"))
                    continue
                lib = " (library)" if row.get("source") == "library" else ""
                print(f"  {row['name']} [{row['class']}]{lib}: {row['summary']}")
            return

        if args.action == "show":
            if not args.name:
                raise SystemExit("usage: authorlm filter show <name>")
            shown = flt.show_filter(manuscript, args.name)
            print(ui.bold(f"Filter '{args.name}' — {shown['path']}"))
            print(ui.dim(f"class = {shown['class']} — {shown['class_help']}"))
            if shown["state"]:
                print(ui.dim(f"state: {shown['state']}"))
            if shown.get("prelude"):
                print(ui.dim(f"prelude = {shown['prelude']}"))
            if shown.get("summaries"):
                print(ui.dim("summaries = true — neighbouring essay summaries in block A"))
            print()
            print(shown["prompt"])
            return

        if args.action == "status":
            report = api.filter_status(db, manuscript, args.file)
            if not report["runs"]:
                print("No filter runs recorded.")
            for r in report["runs"]:
                head = (f"{r['filter']} on {r['file']} [{r['class']}] — "
                        f"{r['status']}, {r['date']}")
                print(ui.bold(head))
                print(f"  units {r['cursor']}/{r['unit_count']} processed; "
                      f"{r['proposed']} proposed, {r['accepted']} accepted, "
                      f"{r['rejected']} rejected, {r['open']} awaiting a "
                      f"verdict")
                print(ui.dim(
                    f"  transport: {r['mode'] or 'not chosen yet'}"
                    + (f"; {r['forms_out']} form(s) out"
                       if r["forms_out"] else "")
                    + (f" — {r['tab_url']}" if r.get("tab_url") else "")))
                if r["class_now"]:
                    print(ui.yellow(
                        f"  !! the artifact's class is now "
                        f"'{r['class_now']}'; this run is '{r['class']}' "
                        f"and will finish as one"))
            for rel in report["orphaned_marks"]:
                print(ui.yellow(
                    f"!! {rel} carries pending forms on disk with no "
                    f"matching staged edit — a crash between composing and "
                    f"writing the threads leaves exactly this. Recover with "
                    f"'filter unmark {rel}'."))
            if report.get("orphan_scan_note"):
                print(ui.dim(report["orphan_scan_note"]))
            return

        if args.action == "edits":
            if not args.file:
                raise SystemExit("usage: authorlm filter edits <essay.md>")
            report = api.filter_edits(db, manuscript, args.file)
            if not report["count"]:
                print(f"No staged filter edits on {report['file']}.")
                return
            for item in report["items"]:
                ref = f" ({item['ref']})" if item["ref"] else ""
                print(f"{ui.cyan(str(item['n']) + '.')} ¶{item['unit']} "
                      f"[{item['state']}]{ref} {item['why']}")
                print(ui.dim(f"    − {gdocs_clamp(item['old'])}"))
                print(f"    + {gdocs_clamp(item['new'])}")
            print(ui.dim("\nBulk verdicts by number: filter triage <essay> "
                         "--accept 1 2 5 | --reject 3 --reason \"…\" | "
                         "--revise 6 --text \"…\""))
            return

        if args.action == "triage":
            if not args.file:
                raise SystemExit("usage: authorlm filter triage <essay.md> "
                                 "--accept … | --reject … --reason \"…\"")
            ops = []
            for token in args.accept or []:
                ops.append({"item": token, "verdict": "accept"})
            for token in args.reject or []:
                ops.append({"item": token, "verdict": "reject",
                            "reason": args.reason})
            for token in args.revise or []:
                ops.append({"item": token, "verdict": "revise",
                            "text": args.text})
            for token in args.undo or []:
                ops.append({"item": token, "verdict": "undo"})
            if not ops:
                raise SystemExit("nothing to record — pass --accept / "
                                 "--reject / --revise / --undo with the "
                                 "numbers from 'filter edits'")
            report = api.filter_triage(db, manuscript, args.file, ops)
            for r in report["results"]:
                if r.get("ok"):
                    print(f"  [{r['item']}] {r['verdict']} → {r['state']}")
                else:
                    print(ui.yellow(f"  [{r['item']}] {r['error']}"))
            print(ui.dim(f"{report['still_proposed']} still awaiting a "
                         f"verdict."))
            return

        if args.action == "prelude":
            if not (args.name and args.file):
                raise SystemExit("usage: authorlm filter prelude <name> "
                                 "<essay.md>  (the registry JSON on stdin, "
                                 "or --native)")
            road = _through_workflow(db, manuscript, args.file, "filter",
                                     args.name, args.skip_reason)
            result = api.filter_prelude(
                db, manuscript, config, args.name, args.file,
                replace=args.replace, native=args.native,
                reply=_stdin_text())
            _record_road(db, manuscript, road)
            _print_filter_warnings(result.get("warnings"))
            if result.get("kind") == "pronunciations":
                if "proposed" not in result:
                    print(ui.dim(
                        f"Pronunciation prelude payload for "
                        f"{result['file']} ({result['unit_count']} units) "
                        f"— no call made. Draft the reply against it and "
                        f"pipe {{\"pronunciations\": [...]}} back into "
                        f"this same command. No unit is judged and the "
                        f"essay is not touched."))
                    _print_filter_payload(result)
                    return
                proposed, suppressed = (result["proposed"],
                                        result["suppressed"])
                print(ui.green(
                    f"{len(proposed)} pronunciation(s) proposed"
                    + (f", {len(suppressed)} suppressed" if suppressed
                       else "") + "."))
                for term in proposed:
                    print(f"  · {term}")
                for term in suppressed:
                    print(ui.dim(f"  (already settled, not re-asked: "
                                 f"{term})"))
                if proposed:
                    print(ui.dim("Rule on them with 'proposal review' — "
                                 "accepting one writes the row into "
                                 "pronunciations.md."))
                if result.get("usage_line"):
                    print(ui.dim(result["usage_line"]))
                return
            if result["registry"] is None:
                print(ui.dim(f"Prelude payload for {result['file']} "
                             f"({result['unit_count']} units) — no call "
                             f"made. Draft the registry against it and pipe "
                             f"{{\"registry\": \"…\"}} back into this same "
                             f"command."))
                _print_filter_payload(result)
                return
            print(ui.green(
                f"Registry {'replaced' if result['replaced'] else 'frozen'} "
                f"for this run ({len(result['registry']):,} chars)."))
            reading = result.get("reading")
            if reading:
                print(ui.dim(
                    f"Shared reading '{reading['group']}' "
                    + ("reused from an earlier pass on this essay — no call."
                       if reading["reused"] else
                       "recorded; the other passes of the family reuse it.")))
            if result["replaced"]:
                print(ui.yellow("!! the run's cached prefix is invalidated "
                                "— on the native path the next unit call "
                                "re-bills blocks S and A."))
            if result.get("usage_line"):
                print(ui.dim(result["usage_line"]))
            return

        if args.action == "run":
            if not (args.name and args.file):
                raise SystemExit("usage: authorlm filter run <name> "
                                 "<essay.md>")
            road = _through_workflow(db, manuscript, args.file, "filter",
                                     args.name, args.skip_reason)
            result = api.filter_run(
                db, manuscript, config, args.name, args.file,
                window=args.window, from_unit=getattr(args, "from_unit", None),
                again=args.again, native=args.native)
            _record_road(db, manuscript, road)
            _print_filter_warnings(result["warnings"])
            start, end = result["window"]
            print(ui.bold(
                f"{result['filter']} [{result['class']}] on "
                f"{result['file']} — units {start}–{end} of "
                f"{result['unit_count']}"))
            if not result["native"]:
                print(ui.dim(
                    "No model call was made. This is the DEFAULT and it is "
                    "the opposite of 'write draft', which calls unless you "
                    "pass --dry-run: here the call is what needs the flag "
                    "(--native), and it needs [filtering] in config.toml "
                    "as well. Draft the reply against the payload below, "
                    "then pipe it into 'filter record'."))
                _print_filter_payload(result)
                return
            print(ui.dim(f"Native run on {result['model']}."))
            print(ui.dim(result["usage_line"] or ""))
            print(json.dumps({"units": result["reply"]["edits"],
                              "keeps": result["reply"]["keeps"]}, indent=2))
            print(ui.dim("Pipe the model's reply into 'filter record' to "
                         "stage it — nothing is staged by the call itself."))
            return

        if args.action == "record":
            if not args.file:
                raise SystemExit("usage: authorlm filter record <essay.md>  "
                                 "(the reply JSON on stdin)")
            reply = _stdin_text()
            if not reply:
                raise SystemExit("the reply JSON travels on stdin — nothing "
                                 "arrived. Nothing was staged and the "
                                 "cursor did not move.")
            result = api.filter_record(db, manuscript, config, args.file,
                                       reply, name=args.name)
            start, end = result["window"]
            print(ui.green(
                f"Recorded units {start}–{end}: {len(result['staged'])} "
                f"proposal(s), {len(result['keeps'])} kept."))
            _print_filter_warnings(result["warnings"])
            if result["remaining"] > 0:
                print(ui.dim(f"{result['remaining']} unit(s) left — "
                             f"'filter run {result['run']['filter']} "
                             f"{result['file']}' assembles the next window."))
            elif result["staged"]:
                print(ui.dim(f"Read them back to the author, then "
                             f"'filter triage {result['file']} --accept …'."))
            return

        if args.action == "apply":
            # RECORD then PUSH, under one name, because from the author's
            # seat those are one act: the proposals reach the tab they rule
            # them in. The DRAFTING step cannot be folded in here — in chat
            # mode `filter run` makes no model call at all, the assistant
            # answers the payload in the conversation, and no CLI process
            # can stand in for that. So this wraps the two verbs that ARE
            # mechanical and leaves the one that is judgment where it is.
            if not args.file:
                raise SystemExit(
                    "usage: authorlm filter apply [<name>] <essay.md>  "
                    "(the reply JSON on stdin)\n"
                    "It records the reply and pushes the proposals into the "
                    "essay's Doc tab in one step. Draft the reply against "
                    "'filter run <name> <essay>' first.")
            reply = _stdin_text()
            if not reply:
                raise SystemExit(
                    "the reply JSON travels on stdin — nothing arrived. "
                    "Nothing was staged, nothing was pushed, and the cursor "
                    "did not move.")
            result = api.filter_record(db, manuscript, config, args.file,
                                       reply, name=args.name)
            start, end = result["window"]
            print(ui.green(
                f"Recorded units {start}–{end}: {len(result['staged'])} "
                f"proposal(s), {len(result['keeps'])} kept."))
            _print_filter_warnings(result["warnings"])
            if result["remaining"] > 0:
                # Pushing a partial run would put half an essay's forms in
                # the tab and commit the run to the Doc road before the rest
                # of it has been judged. The road is chosen once, so it is
                # chosen when the run is complete.
                print(ui.dim(
                    f"{result['remaining']} unit(s) left — nothing pushed "
                    f"yet. 'filter run {result['run']['filter']} "
                    f"{result['file']}' assembles the next window; the "
                    f"apply that completes the run is the one that pushes."))
                return
            if not result["staged"]:
                print(ui.dim("No proposals, so there is nothing to push and "
                             "this run has taken no road."))
                return
            args.action = "push"          # fall through to the push branch

        if args.action == "push":
            if not args.file:
                raise SystemExit("usage: authorlm filter push <essay.md>")
            def _push_bridge():
                from . import gdocs as _gd

                try:
                    return (_gd.get_service(config, args.workspace,
                                            interactive=True),
                            _gd.get_docs_service(config, args.workspace,
                                                 interactive=True))
                except ValueError as err:
                    # The local road needs no credentials and is the
                    # DEFAULT and the recommendation — an author without
                    # a Doc bridge must never be left thinking the pass
                    # is unavailable.
                    raise ValueError(
                        f"{err}\nThe Doc road needs the [gdocs] bridge. "
                        f"The local road does not: 'filter resolve "
                        f"{args.file} --pause' writes the same "
                        f"<<old>>{{{{new}}}} forms into the file in your "
                        f"vault, and 'filter resolve {args.file}' "
                        f"finalizes them.") from err

            result = api.filter_push(db, manuscript, config, args.file,
                                     services=_push_bridge, name=args.name)
            _print_filter_warnings(result["warnings"])
            for t, why in result["failed"]:
                print(ui.yellow(f"  could not write [{t['id'][:8]}]: {why}"
                                " — left accepted"))
            if not result["written"]:
                print(ui.yellow(
                    "Nothing landed in the Doc, so this run has NOT taken "
                    "the Doc road — the local settle is still open to it."))
                return
            print(ui.green(f"{result['written']} change(s) written into "
                           f"{result['file']}'s tab")
                  + ui.dim(f" — {result['url']}"))
            print(ui.dim(
                "Old text struck through, the new text beside it in green. "
                "The tab is where you rule on these: leave a change alone "
                "to take it, empty its green half to turn it down, or "
                "reword the green half to make it yours — your wording "
                f"wins. Then 'filter resolve {result['file']}' reads the "
                "tab back and records every one of those verdicts."))
            if result["local_unchanged"]:
                print(ui.dim(
                    f"The file on your disk still holds {result['file']} "
                    "exactly as it was, and it will not push to Docs "
                    "until this is finished."))
            else:
                # The push levels the tab from the local file, and that
                # goes through `normalize_markdown` — so on a file that
                # was not already canonical the bytes DID move. Saying
                # "exactly as it was" there is false, and an author who
                # later finds a diff they were told did not exist has
                # been given a reason to distrust the whole road.
                print(ui.dim(
                    f"The file on your disk still holds the OLD "
                    f"{result['file']} — none of these changes is in it "
                    f"— but the push did rewrite it once, into canonical "
                    f"markdown (list markers, spacing, trailing "
                    f"whitespace; not a word of the prose). That is the "
                    f"same normalization every 'doc push' does. It will "
                    f"not push to Docs again until this is finished."))
            return

        if args.action == "resolve":
            if not args.file:
                raise SystemExit("usage: authorlm filter resolve <essay.md> "
                                 "[--pause]")
            def _doc_bridge():
                from . import gdocs as _gd

                return (_gd.get_service(config, args.workspace,
                                        interactive=True),
                        _gd.get_docs_service(config, args.workspace,
                                             interactive=True))

            # A CALLABLE, not two arguments: the local road must work
            # with no credentials, so nothing here can pop a consent
            # window unless the run actually took the Doc road.
            result = api.filter_resolve(db, manuscript, config, args.file,
                                       pause=args.pause, name=args.name,
                                       services=_doc_bridge)
            _print_filter_warnings(result["warnings"])
            if result["paused"]:
                print(ui.green(
                    f"Marked {result['file']} with {result['forms']} "
                    f"change(s) — open it and edit any of the {{{{new}}}} "
                    f"halves you want to reword, then 'filter resolve "
                    f"{result['file']}' with no flag to finalize."))
                print(ui.dim("The file will not push to Docs while it is "
                             "marked, and every observer still reads the "
                             "original text."))
                return
            made = result.get("accepted", result["forms"])
            if result.get("mode") == "doc":
                print(ui.green(
                    f"Finalized: {made} change(s) made final in "
                    f"{result['file']}"
                    + (f", {len(result['diffs'])} of them in your wording "
                       f"rather than mine" if result["diffs"] else "")
                    + "."))
            else:
                print(ui.green(f"Applied: {made} change(s) made "
                               f"final in {result['file']}."))
            for d in result["diffs"]:
                print(ui.dim(f"  «{gdocs_clamp(d['proposal'])}» → "
                             f"«{gdocs_clamp(d['final'])}»"))
            for row in result["falsified_prefix"]:
                units = ", ".join(str(u) for u in row["downstream"])
                print(ui.yellow(
                    f"!! n={row['n']} rejected. Units {units} were drafted "
                    f"after it and may have assumed it.\n"
                    f"   Re-run the tail if their edits depended on it:  "
                    f"filter run {result['run']['filter']} "
                    f"{result['file']} --from {row['n']}"))
            summary = result["summary"]
            if summary["rebuilt"]:
                print(ui.dim("summary rebuilt; downstream marked "
                             "upstream_stale"))
                if summary["usage"]:
                    print(ui.dim(summary["usage"]))
            elif summary["error"]:
                print(ui.yellow(f"summary rebuild failed "
                                f"({summary['error']}) — run 'summarize "
                                f"rebuild {result['file']}'"))
            _print_pattern_candidate(result.get("pattern_candidate"))
            if result.get("tab_still_marked"):
                print(ui.dim(
                    f"The Doc tab still shows the struck-and-green marks: "
                    f"a resolve that also re-pushed could fail halfway on "
                    f"the network after the evidence was recorded, so it "
                    f"does not. Your next 'doc push {result['file']}' "
                    f"clears them."))
            print(ui.dim("Nothing here was filed against any of your goals: "
                         "a filter pass is hygiene, not work toward a "
                         "declared aim, and recording it as if it were "
                         "would make that goal's completion report say "
                         "something untrue."))
            return

        if args.action == "unmark":
            if not args.file:
                raise SystemExit("usage: authorlm filter unmark <essay.md>")
            def _unmark_bridge():
                from . import gdocs as _gd

                return (_gd.get_service(config, args.workspace,
                                        interactive=True),
                        _gd.get_docs_service(config, args.workspace,
                                             interactive=True))

            result = api.filter_unmark(db, manuscript, args.file,
                                       force=args.force,
                                       services=_unmark_bridge)
            for warn in result["marker_warnings"]:
                print(ui.yellow(f"  {warn}"))
            if result["mode"] == "doc":
                print(ui.green(
                    f"{result['file']}'s tab rebuilt clean; "
                    f"{result['reopened']} form(s) returned to 'accepted' "
                    f"— 'filter resolve' applies them, 'filter triage "
                    f"--undo' reopens them."))
                print(ui.dim(
                    "The tab was rebuilt from the file on disk, so it now "
                    "shows the essay as it stands there — anything typed "
                    "into that tab since the push is gone. The file itself "
                    "was never touched: it has held the old text "
                    "throughout."))
                return
            print(ui.green(
                f"{result['file']} restored to its original text; "
                f"{result['reopened']} form(s) returned to 'accepted' — "
                f"'filter resolve' applies them, 'filter triage --undo' "
                f"reopens them."))
            return

        if args.action == "rollback":
            if not args.file:
                raise SystemExit("usage: authorlm filter rollback <essay.md>")
            result = api.filter_rollback(db, manuscript, config, args.file,
                                         name=args.name)
            print(ui.green(f"{result['file']} restored to the run's pinned "
                           f"version ({result['restored_chars']:,} chars)."))
            print(ui.dim("The verdicts stay: they are evidence, and "
                         "evidence is not undone by putting text back."))
            return

        if args.action == "abandon":
            if not args.file:
                raise SystemExit("usage: authorlm filter abandon <essay.md>")
            result = api.filter_abandon(db, manuscript, args.file,
                                        name=args.name)
            print(ui.green(f"Run dropped; {result['withdrawn']} open "
                           f"proposal(s) withdrawn."))
            return
    except (LookupError, ValueError, RuntimeError) as err:
        sys.exit(f"error: {err}")


def _lens_autopush(db, manuscript, args, target: str, staged: int) -> None:
    """The Doc road is the standing protocol (author ruling 2026-09-01:
    "always add these to the doc using the old/new syntax"): every lens
    verb that stages an edit pushes it in the same turn unless --no-push.
    A push failure is reported, never fatal — the edits are safe on disk
    and 'lens push <essay>' retries."""
    from . import api
    if not staged or getattr(args, "no_push", False):
        if staged:
            print(ui.dim(f"{staged} edit(s) staged and NOT pushed (--no-push); "
                         f"'lens push {target}' sends them to the tab."))
        return
    config = _load_config(args)

    def _doc_bridge():
        from . import gdocs as _gd
        return (_gd.get_service(config, args.workspace, interactive=True),
                _gd.get_docs_service(config, args.workspace, interactive=True))
    try:
        result = api.lens_push(db, manuscript, config, target,
                               services=_doc_bridge,
                               supersede=getattr(args, "supersede", False))
    except (LookupError, ValueError, RuntimeError) as err:
        print(ui.yellow(f"staged {staged} edit(s) but the push did not land: "
                        f"{err} — 'lens push {target}' retries."))
        return
    _print_filter_warnings(result["warnings"])
    for t, why in result["failed"]:
        print(ui.yellow(f"  failed to land: «{gdocs_clamp(t['proposed_old'])}» "
                        f"— {why}"))
    print(ui.green(f"Pushed {result['written']} lens form(s) into "
                   f"{result['file']}'s tab → {result['url']}"))
    print(ui.dim("Findings WITHOUT a rewrite do not reach the Doc — they are "
                 f"judgment findings; read them with 'lens findings {target}' "
                 "and rule with 'lens review <gd-id>'."))


def gdocs_clamp(text: str, limit: int = 90) -> str:
    return clamp(text or "", limit)


def _morph_autopush(db, manuscript, args, target: str, staged: int) -> None:
    """`_lens_autopush`'s pattern for morph: every `morph run` that
    stages an edit pushes it in the same turn unless `--no-push` — this
    is the piece that actually lets the author see a proposal (design
    §10). A push failure is reported, never fatal: the edits are safe
    staged locally and `morph push <file>` retries."""
    from . import api

    if not staged or getattr(args, "no_push", False):
        if staged:
            print(ui.dim(f"{staged} edit(s) staged and NOT pushed (--no-push); "
                         f"'morph push {target}' sends them to the tab."))
        return
    config = _load_config(args)

    def _doc_bridge():
        from . import gdocs as _gd
        return (_gd.get_service(config, args.workspace, interactive=True),
                _gd.get_docs_service(config, args.workspace, interactive=True))
    try:
        result = api.morph_push(db, manuscript, config, target,
                                services=_doc_bridge,
                                supersede=getattr(args, "supersede", False))
    except (LookupError, ValueError, RuntimeError) as err:
        print(ui.yellow(f"staged {staged} edit(s) but the push did not land: "
                        f"{err} — 'morph push {target}' retries."))
        return
    for w in result["warnings"]:
        print(ui.dim(w))
    for t, why in result["failed"]:
        print(ui.yellow(f"  failed to land: «{gdocs_clamp(t['proposed_old'])}» "
                        f"— {why}"))
    print(ui.green(f"Pushed {result['written']} morph form(s) into "
                   f"{result['file']}'s tab → {result['url']}"))


def cmd_morph(args):
    """`morph run <file> [--full]` — combined-call paragraph-defect
    detection (design: docs/morph-design.md). Always native (there is
    no chat/subagent-drafted path — the rubric is fixed prose, not a
    payload a collaborator drafts against), so it always makes the
    call and always prints `llm.stats_line()` afterward, matching the
    convention every other verb that spends tokens already follows."""
    from . import api, morph

    db = _open_db(args)
    manuscript = _manuscript(db, args)

    if args.action == "run":
        target = args.file or args.name
        if not target:
            raise SystemExit("usage: authorlm morph run <essay.md> [--full]")
        session, _ = api.ensure_session(db, manuscript)
        llm = api.LLMClient(_load_config(args))
        if not llm.enabled:
            raise SystemExit("error: [llm] is not enabled in config.toml — "
                             "morph always makes a live call, there is no "
                             "payload-print path")
        try:
            result = morph.run(db, manuscript, session, llm, target,
                               full=args.full)
        except (LookupError, morph.NoRubric) as err:
            raise SystemExit(f"error: {err}")
        if result.get("note"):
            print(result["note"])
            return
        print(f"morph on {result['scope']}: {result['checked']} "
              f"paragraph(s) checked, {len(result['findings'])} finding(s)"
              + (f", {result['dropped_ungrounded']} dropped ungrounded"
                 if result.get("dropped_ungrounded") else "") + ".")
        for f in result["findings"]:
            meta = _json_loads_metadata(f)
            # A judgment is staged too, as an insertion tag (2026-09-27), so
            # the label reads the finding's kind, not whether a thread exists.
            if meta.get("judgment"):
                tag = " [judgment tag staged]" if meta.get("edit_thread") \
                    else " [judgment, tag refused]"
            else:
                tag = " [rewrite staged]" if meta.get("edit_thread") \
                    else " [rewrite refused]"
            print(f"  [{meta.get('rule', '?')}]{tag} {f['explanation']}")
        for r in result.get("edits_refused", []):
            print(ui.yellow(f"  refused: «{r['quote']}» — {r['reason']}"))
        print(llm.stats_line() or "")
        _morph_autopush(db, manuscript, args, result["scope"],
                        len(result.get("edits_staged", [])))
        return
    if args.action == "push":
        target = args.name or args.file
        if not target:
            raise SystemExit("usage: authorlm morph push <essay.md> "
                             "[--supersede]")
        config = _load_config(args)

        def _doc_bridge():
            from . import gdocs as _gd
            return (_gd.get_service(config, args.workspace, interactive=True),
                    _gd.get_docs_service(config, args.workspace,
                                         interactive=True))
        try:
            result = api.morph_push(db, manuscript, config, target,
                                    services=_doc_bridge,
                                    supersede=args.supersede)
        except (LookupError, ValueError, RuntimeError) as err:
            raise SystemExit(f"error: {err}")
        for w in result["warnings"]:
            print(ui.dim(w))
        for t, why in result["failed"]:
            print(ui.yellow(f"  failed to land: «{gdocs_clamp(t['proposed_old'])}» "
                            f"— {why}"))
        print(ui.green(f"Pushed {result['written']} morph form(s) into "
                       f"{result['file']}'s tab → {result['url']}"))
        return
    if args.action == "resolve":
        target = args.name or args.file
        if not target:
            raise SystemExit("usage: authorlm morph resolve <essay.md>")
        config = _load_config(args)

        def _doc_bridge():
            from . import gdocs as _gd
            return (_gd.get_service(config, args.workspace, interactive=True),
                    _gd.get_docs_service(config, args.workspace,
                                         interactive=True))
        try:
            result = api.morph_resolve(db, manuscript, config, target,
                                       services=_doc_bridge)
        except (LookupError, ValueError) as err:
            raise SystemExit(f"error: {err}")
        for w in result["warnings"]:
            print(ui.dim(w))
        print(ui.green(
            f"Finalized: {result['accepted']} morph change(s) made final "
            f"in {result['file']}"
            + (f", {len(result['diffs'])} of them in your wording rather "
               f"than mine" if result["diffs"] else "")
            + (f"; {result['declined']} declined" if result["declined"]
               else "") + "."))
        for d in result["diffs"]:
            print(ui.dim(f"  «{gdocs_clamp(d['proposal'])}» → "
                         f"«{gdocs_clamp(d['final'])}»"))
        fv = result.get("findings") or {}
        if fv.get("accepted") or fv.get("rejected"):
            print(ui.dim(f"Findings ruled by the tab: {fv['accepted']} "
                         f"accepted, {fv['rejected']} rejected. Accepted "
                         f"judgments now stand as [Judgment: …] tags — "
                         f"'lens repair {result['file']}' acts on them."))
        if result["summary"]["rebuilt"]:
            print("summary rebuilt; downstream marked upstream_stale")
        if result.get("pattern_candidate"):
            print(ui.dim("Pattern candidate from your post-edits: "
                         f"{result['pattern_candidate'][:80]}…"))
        if result["tab_still_marked"]:
            print(ui.dim("The Doc tab keeps its struck-and-green marks "
                         f"until your next 'doc push {result['file']}'."))
        return
    if args.action == "review":
        decisions = [d for d, on in (("accepted", args.accept),
                                     ("rejected", args.reject),
                                     ("modified", args.modify),
                                     ("deferred", args.defer)) if on]
        by_id = bool(args.name) and args.name.startswith("gd-")
        if not args.name or not (args.name.isdigit() or by_id) \
                or len(decisions) != 1:
            raise SystemExit("usage: authorlm morph review <n | gd-id> "
                             "--accept|--reject|--modify|--defer "
                             '[--explain "why"]  (ids from morph findings)')
        session, _ = api.ensure_session(db, manuscript)
        result = api.review(db, manuscript, session,
                            args.name if by_id else int(args.name),
                            decisions[0], args.explain,
                            llm=api.LLMClient(_load_config(args)),
                            kinds=(morph.MORPH_KIND,))
        print(f"Recorded: [{args.name}] {decisions[0]}"
              + (f" — “{args.explain}”" if args.explain else ""))
        # As with lens (§7.2): the finding's verdict and its staged edit
        # are independent — this records the verdict on the FINDING;
        # settling the actual edit still happens in the Doc (leave it =
        # accept, empty/delete it = decline) and 'morph resolve <file>'
        # reads that back and finalizes it.
        gmeta = _json_loads_metadata(result["guidance"])
        if gmeta.get("edit_thread"):
            print(ui.dim(
                "This finding's edit is staged/pushed separately — settle "
                "it in the Doc, then 'morph resolve <file>' reads the "
                "verdict back and finalizes the text."))
        return
    raise SystemExit(f"usage: authorlm morph {{run,push,resolve,review}} …  "
                     f"(got {args.action!r})")


def _json_loads_metadata(row) -> dict:
    import json as _json

    return _json.loads(row.get("metadata") or "{}")


def cmd_lens(args):
    import json as _json

    from . import api, lenses

    db = _open_db(args)
    manuscript = _manuscript(db, args)

    if args.action == "add":
        prompt = _stdin_text()
        if not args.name or not prompt:
            raise SystemExit("usage: authorlm lens add <name>  "
                             "(the lens prompt on stdin)")
        try:
            path = lenses.add_lens(manuscript, args.name, prompt)
        except (lenses.LensError, ValueError) as err:
            raise SystemExit(f"error: {err}")
        print(f"Lens '{args.name}' ratified → {path}")
        return

    if args.action == "promote":
        if not args.name:
            raise SystemExit("usage: authorlm lens promote <name>")
        try:
            path = lenses.promote_lens(manuscript, args.name)
        except (lenses.LensError, LookupError, ValueError) as err:
            raise SystemExit(f"error: {err}")
        print(f"Lens '{args.name}' moved to the library → {path}\n"
              f"Every book now sees it; run it by name, or name it in "
              f"'lens sweep --only {args.name}'.")
        return

    if args.action == "show":
        if not args.name:
            raise SystemExit("usage: authorlm lens show <name>")
        path = lenses._lens_path(manuscript, args.name)
        if not path.is_file():
            raise SystemExit(f"error: no lens '{args.name}' "
                             "('lens list' shows them).")
        src = " (library)" if lenses.lens_source(manuscript, args.name) \
            == "library" else ""
        print(ui.bold(f"Lens '{args.name}'{src} — {path}"))
        try:
            meta, _body = lenses.parse_lens(path.read_text(encoding="utf-8"))
            print(ui.dim(f"class {meta['class']}; inputs "
                         f"{', '.join(meta['inputs'])}"
                         + (f"; targets {', '.join(meta['targets'])}"
                            if meta['targets'] else "")
                         + f"; examples {meta['examples']}"))
        except lenses.LensError as err:
            print(ui.yellow(f"MALFORMED front matter: {err}"))
        print(path.read_text(encoding="utf-8").rstrip())
        return

    if args.action == "list":
        rows = lenses.list_lenses(manuscript)
        if not rows:
            print("No lenses defined. Create one: authorlm lens add "
                  "<name>  (prompt on stdin)")
        for row in rows:
            if row.get("error"):
                print(f"  {row['name']}: MALFORMED — {row['error']}")
                continue
            tgt = f" → {','.join(row['targets'])}" if row["targets"] else ""
            lib = " (library)" if row.get("source") == "library" else ""
            print(f"  {row['name']}{lib} [{row['class']}{tgt}]: "
                  f"{row['summary']}")
        return
    if args.action == "findings":
        target = args.name or args.file
        if not target:
            raise SystemExit("usage: authorlm lens findings <essay.md> [--all]")
        try:
            rows = lenses.findings(db, manuscript, target, all_states=args.all)
        except LookupError as err:
            raise SystemExit(f"error: {err}")
        if not rows:
            print(f"No {'lens findings' if args.all else 'open lens findings'} "
                  f"on {target}.")
            return
        for r in rows:
            tags = []
            if r["edit_thread"]:
                tags.append("edit staged")
            if r["footnote"]:
                tags.append("footnote requested")
            if r.get("judgment"):
                tags.append("judgment")
            if r["also_flagged_by"]:
                tags.append("also: " + ", ".join(r["also_flagged_by"]))
            if r["target_file"]:
                tags.append(f"→ {r['target_file']}")
            if not r["present"]:
                tags.append("QUOTE NO LONGER IN FILE")
            print(f"{r['id'][:11]}  [{r['lens']}] "
                  + (f"{r['rule']} " if r["rule"] else "")
                  + (f"({', '.join(tags)})" if tags else "")
                  + ("" if r["state"] == "proposed" else f"  {r['state']}"))
            print(f"    On “{(r['quote'] or '')[:160]}”")
            note = r["note"].split("] ", 1)[-1]
            print(ui.dim(f"    {note[:400]}"))
        print(ui.dim("Verdicts: lens review <gd-id> --accept|--reject "
                     "[--explain \"why\"] (the id prefix printed above)."))
        return
    if args.action == "unmark":
        target = args.name or args.file
        if not target:
            raise SystemExit("usage: authorlm lens unmark <essay.md> [--force]")
        config = _load_config(args)
        def _doc_bridge():
            from . import gdocs as _gd
            return (_gd.get_service(config, args.workspace, interactive=True),
                    _gd.get_docs_service(config, args.workspace,
                                         interactive=True))
        try:
            res = api.lens_unmark(db, manuscript, target, force=args.force,
                                  services=_doc_bridge)
        except (LookupError, ValueError, RuntimeError) as err:
            raise SystemExit(f"error: {err}")
        print(ui.green(f"{res['reopened']} lens form(s) returned to staged; "
                       f"{res['file']}'s tab rebuilt from the file."))
        print(ui.yellow("--force: anything typed in that tab since the push "
                        "is gone."))
        return
    if args.action == "repair":
        target = args.name or args.file
        if not target:
            raise SystemExit("usage: authorlm lens repair <essay.md> [--native | "
                             "--reply <json> | --dismiss <ids> --reason …] "
                             "[--out PATH] [--no-push]")
        session, _ = api.ensure_session(db, manuscript)
        if args.dismiss:
            if not args.reason:
                raise SystemExit("--dismiss needs --reason, the author's words")
            ids = [x.strip() for x in args.dismiss.split(",") if x.strip()]
            try:
                res = lenses.dismiss_judgments(db, manuscript, target, ids,
                                               args.reason)
            except LookupError as err:
                raise SystemExit(f"error: {err}")
            print(f"Dismissed {len(res['dismissed'])} judgment(s)"
                  + (f"; not found: {', '.join(res['missing'])}"
                     if res["missing"] else "") + ".")
            _lens_autopush(db, manuscript, args, res["file"], len(res["staged"]))
            return
        try:
            payload = lenses.assemble_repair(db, manuscript, target)
        except (LookupError, ValueError) as err:
            raise SystemExit(f"error: {err}")
        reply = None
        if args.reply:
            from pathlib import Path as _P
            try:
                reply = _json.loads(_P(args.reply).read_text(encoding="utf-8"))
            except (OSError, _json.JSONDecodeError) as err:
                raise SystemExit(f"error: cannot read --reply: {err}")
        elif args.native:
            llm = api.LLMClient(_load_config(args))
            if not llm.enabled:
                raise SystemExit("--native needs the LLM enabled in config")
            reply = llm.complete_json(payload.system, payload.user)
            if not isinstance(reply, dict):
                raise SystemExit("the model returned no usable reply; re-run, "
                                 "or answer the printed payload and --reply")
        else:
            text = payload.render()
            if args.out:
                from pathlib import Path as _P
                _P(args.out).write_text(text, encoding="utf-8")
                print(f"repair payload → {args.out} ({len(text):,} chars; "
                      f"{len(payload.tags)} judgment(s)). No model call was "
                      f"made; answer it and 'lens repair {payload.file} "
                      "--reply <json>', or re-run with --native.")
            else:
                print(text)
            return
        res = lenses.record_repairs(db, manuscript, session, target, reply,
                                    payload=payload)
        print(f"Repair of {res['file']}: {len(res['staged'])} rewrite(s) staged, "
              f"{len(res['questions'])} question(s), {len(res['intents'])} "
              f"intent(s) filed, {len(res['refused'])} refused.")
        for q in res["questions"]:
            print(ui.yellow(f"  question on {q['id']} (unit {q['n']}): {q['text']}"))
        for i in res["intents"]:
            print(f"  intent {i['intent'][:9]} ← {i['id']}: {i['text']}")
        for r in res["refused"]:
            print(ui.yellow(f"  refused {r['id']}: {r['reason']}"))
        if args.native:
            print(llm.stats_line() or "")
        _lens_autopush(db, manuscript, args, res["file"], len(res["staged"]))
        return
    if args.action == "status":
        target = args.name or args.file
        if not target:
            raise SystemExit("usage: authorlm lens status <essay.md>")
        try:
            batches = lenses.status(db, manuscript, target)
        except LookupError as err:
            raise SystemExit(f"error: {err}")
        if not batches:
            print(f"No lens findings on {target}.")
            return
        for b in batches:
            stale = (" STALE: " + ", ".join(sorted(set(b["stale"])))
                     if b["stale"] else "")
            states = ", ".join(f"{k} {v}" for k, v in sorted(b["states"].items()))
            print(f"{b['lens']} ({b['source']}) {str(b['created_at'])[:16]} — "
                  f"{b['count']} finding(s): {states}"
                  + (f"; {b['unverified']} target quote(s) unverified"
                     if b["unverified"] else "") + ui.yellow(stale))
            for rule, n in sorted(b["rules"].items(), key=lambda kv: -kv[1]):
                print(ui.dim(f"    {n:2d} × {rule}"))
        return
    if args.action == "sweep":
        target = args.name or args.file
        if not target:
            raise SystemExit("usage: authorlm lens sweep <essay.md> "
                             "[--native] [--only a,b] [--skip a,b] [--out DIR]")
        only = [x.strip() for x in (args.only or "").split(",") if x.strip()]
        skip = [x.strip() for x in (args.skip or "").split(",") if x.strip()]
        try:
            names = lenses.sweep_order(manuscript, only or None, skip or None)
        except LookupError as err:
            raise SystemExit(f"error: {err}")
        if args.native and not args.no_push and not args.supersede:
            out_now = lenses.forms_out(db, manuscript, target)
            if out_now:
                raise SystemExit(
                    f"{out_now} lens form(s) are already out in {target}'s "
                    f"tab. Rule on them there and 'lens resolve {target}' "
                    f"first, or re-run with --supersede to withdraw them, "
                    f"before spending eight model calls on a sweep whose "
                    f"forms could not land.")
        from pathlib import Path as _P
        from .revisions import read_manuscript_files as _rmf
        files = _rmf(_P(manuscript["path"]))
        cache: dict = {}
        session, _ = api.ensure_session(db, manuscript)
        llm = api.LLMClient(_load_config(args)) if args.native else None
        if llm is not None and not llm.enabled:
            raise SystemExit("--native needs the LLM enabled in config")
        batch_ids = []
        staged_total = 0
        outdir = _P(args.out) if args.out else None
        if outdir:
            outdir.mkdir(parents=True, exist_ok=True)
        for name in names:
            try:
                payload = lenses.assemble(db, manuscript, name, target,
                                          files=files, inputs_cache=cache)
            except (LookupError, ValueError) as err:
                print(ui.yellow(f"{name}: skipped — {err}"))
                continue
            if llm is None:
                text = payload.render(name)
                if outdir:
                    dest = outdir / f"{name}.payload"
                    dest.write_text(text, encoding="utf-8")
                    print(f"{name}: payload → {dest} ({len(text):,} chars)")
                else:
                    print(text)
                continue
            result = lenses.run_lens(db, manuscript, session, name,
                                     payload.file, llm, payload=payload)
            batch_ids.append(result["batch_id"])
            staged_total += len(result["edits_staged"])
            print(f"{name}: {len(result['findings'])} finding(s)"
                  + (f", {len(result['edits_staged'])} edit(s) staged"
                     if result["edits_staged"] else "")
                  + (f", {result['dropped_ungrounded']} ungrounded dropped"
                     if result["dropped_ungrounded"] else "")
                  + (f", {len(result['refused_targets'])} refused (target "
                     "not declared)" if result["refused_targets"] else ""))
            for i, row in enumerate(result["findings"], start=1):
                print(f"  [{i}] {row['suggestion']}")
        if llm is not None:
            linked = lenses.link_overlaps(db, batch_ids)
            print(ui.dim(f"{linked} finding(s) cross-linked across lenses. "
                         f"Verdicts: 'lens findings {target}' then lens review "
                         f"<gd-id> --accept|--reject [--explain]."))
            print(llm.stats_line() or "")
            _lens_autopush(db, manuscript, args, target, staged_total)
        else:
            print(ui.dim("No model call was made (the default). Answer each "
                         "payload's contract and 'lens register <name> "
                         f"{target} --reply <json>'; or re-run with --native."))
        return

    if args.action == "review":
        decisions = [d for d, on in (("accepted", args.accept),
                                     ("rejected", args.reject),
                                     ("modified", args.modify),
                                     ("deferred", args.defer)) if on]
        by_id = bool(args.name) and args.name.startswith("gd-")
        if not args.name or not (args.name.isdigit() or by_id) \
                or len(decisions) != 1:
            raise SystemExit("usage: authorlm lens review <n | gd-id> "
                             "--accept|--reject|--modify|--defer "
                             '[--explain "why"]  (ids from lens findings)')
        session, _ = api.ensure_session(db, manuscript)
        result = api.review(db, manuscript, session,
                            args.name if by_id else int(args.name),
                            decisions[0], args.explain,
                            llm=api.LLMClient(_load_config(args)),
                            kinds=(lenses.LENS_KIND,))
        print(f"Recorded: [{args.name}] {decisions[0]}"
              + (f" — “{args.explain}”" if args.explain else ""))
        if result.get("seeded_belief"):
            print(ui.dim("Your explanation seeded a candidate belief: "
                         f"\"{result['seeded_belief']['statement']}\""))
        # §7.2's ruling: finding verdicts and staged edits are
        # INDEPENDENT — accepting the finding does not settle its edit,
        # and the author is told so rather than left to infer it.
        gmeta = _json.loads(result["guidance"].get("metadata") or "{}")
        tid = gmeta.get("edit_thread")
        if tid:
            thread = db.one("SELECT * FROM doc_threads WHERE id = ?",
                            (tid,))
            if thread and thread["state"] in ("proposed", "accepted",
                                              "written"):
                where = ("in the Doc tab" if thread["state"] == "written"
                         else "staged")
                print(ui.dim(
                    f"This finding's edit is still open ({where}) — the "
                    f"verdict on the finding does not settle it. "
                    f"'lens push {gmeta.get('file', '<file>')}' / "
                    f"'lens resolve {gmeta.get('file', '<file>')}' run "
                    f"the edit's own road."))
        return

    if args.action in ("push", "resolve"):
        target = args.name or args.file
        if not target:
            raise SystemExit(f"usage: authorlm lens {args.action} "
                             f"<essay.md>")
        config = _load_config(args)

        def _doc_bridge():
            from . import gdocs as _gd

            return (_gd.get_service(config, args.workspace,
                                    interactive=True),
                    _gd.get_docs_service(config, args.workspace,
                                         interactive=True))

        try:
            if args.action == "push":
                result = api.lens_push(db, manuscript, config, target,
                                       services=_doc_bridge,
                                       supersede=args.supersede)
                _print_filter_warnings(result["warnings"])
                print(ui.green(
                    f"Pushed {result['written']} lens form(s) into "
                    f"{result['file']}'s tab → {result['url']}"))
                for t, why in result["failed"]:
                    print(ui.yellow(f"  failed to land: «"
                                    f"{gdocs_clamp(t['proposed_old'])}» "
                                    f"— {why}"))
                print(ui.dim("Resolve them in the Doc, then "
                             f"'lens resolve {result['file']}'."))
            else:
                result = api.lens_resolve(db, manuscript, config, target,
                                         services=_doc_bridge)
                _print_filter_warnings(result["warnings"])
                print(ui.green(
                    f"Finalized: {result['accepted']} lens change(s) made "
                    f"final in {result['file']}"
                    + (f", {len(result['diffs'])} of them in your wording "
                       f"rather than mine" if result["diffs"] else "")
                    + (f"; {result['declined']} declined"
                       if result["declined"] else "") + "."))
                for d in result["diffs"]:
                    print(ui.dim(f"  «{gdocs_clamp(d['proposal'])}» → "
                                 f"«{gdocs_clamp(d['final'])}»"))
                fv = result.get("findings") or {}
                if fv.get("accepted") or fv.get("rejected"):
                    print(ui.dim(f"Findings ruled by the tab: {fv['accepted']} "
                                 f"accepted, {fv['rejected']} rejected. Accepted "
                                 f"judgments now stand as [Judgment: …] tags — "
                                 f"'lens repair {result['file']}' acts on them."))
                if result["summary"]["rebuilt"]:
                    print("summary rebuilt; downstream marked "
                          "upstream_stale")
                if result.get("pattern_candidate"):
                    print(ui.dim("Pattern candidate from your post-edits: "
                                 f"{result['pattern_candidate'][:80]}…"))
                if result["tab_still_marked"]:
                    print(ui.dim(
                        "The Doc tab keeps its struck-and-green marks "
                        f"until your next 'doc push {result['file']}'."))
        except (LookupError, ValueError) as err:
            raise SystemExit(f"error: {err}")
        return

    if not args.name or not args.file:
        raise SystemExit(f"usage: authorlm lens {args.action} <name> <file>")
    session, _ = api.ensure_session(db, manuscript)
    if args.action == "run":
        road = _through_workflow(db, manuscript, args.file, "lens",
                                 args.name, args.skip_reason)
        try:
            meta_, _body_ = lenses.load_lens(manuscript, args.name)
        except (LookupError, ValueError) as err:
            raise SystemExit(f"error: {err}")
        _record_road(db, manuscript, road)
        if meta_.get("grain") == "poem" and not args.poem:
            # The whole-file loop at poem grain: one payload per poem.
            try:
                payloads = lenses.assemble_poems(db, manuscript, args.name,
                                                 args.file)
            except (LookupError, ValueError) as err:
                raise SystemExit(f"error: {err}")
            if not args.native:
                if not args.out:
                    raise SystemExit(
                        f"lens '{args.name}' reads one poem at a time; "
                        f"{args.file} has {len(payloads)}. Pass --out <dir> "
                        "to write one payload per poem, or --poem <n|title> "
                        "for one.")
                from pathlib import Path as _P
                outdir = _P(args.out)
                outdir.mkdir(parents=True, exist_ok=True)
                import re as _re
                for pl in payloads:
                    slug_ = _re.sub(r"[^a-z0-9]+", "-",
                                   pl.poem["title"].lower()).strip("-")[:40]
                    path = outdir / f"{pl.poem['n']:02d}-{slug_}.payload"
                    path.write_text(pl.render(args.name), encoding="utf-8")
                    print(f"payload → {path}  (register: lens register "
                          f"{args.name} {pl.file} --poem {pl.poem['n']} "
                          f"--reply <json>)")
                print(f"{len(payloads)} poem payload(s); no model call was "
                      "made.")
                return
            llm = api.LLMClient(_load_config(args))
            if not llm.enabled:
                raise SystemExit("--native needs the LLM enabled")
            total = 0
            for pl in payloads:
                try:
                    res = lenses.run_lens(db, manuscript, session, args.name,
                                          pl.file, llm, payload=pl)
                except (LookupError, ValueError) as err:
                    print(ui.yellow(f"  {pl.poem['title']}: {err}"))
                    continue
                total += len(res["findings"])
                print(f"  {pl.poem['n']:2d} {pl.poem['title']}: "
                      f"{len(res['findings'])} finding(s)"
                      + (f", {res['dropped_ungrounded']} ungrounded dropped"
                         if res["dropped_ungrounded"] else ""))
            print(f"Lens '{args.name}' on {payloads[0].file}: {total} "
                  f"finding(s) across {len(payloads)} poem(s).")
            _lens_autopush(db, manuscript, args, payloads[0].file, total)
            print(ui.dim(llm.stats_line()))
            return
        try:
            payload = lenses.assemble(db, manuscript, args.name, args.file,
                                      poem=args.poem)
        except (LookupError, ValueError) as err:
            raise SystemExit(f"error: {err}")
        if not args.native:
            # THE FLAG POLARITY (design §6, the ruled pattern): no call
            # without --native. The payload is printed for the chat agent
            # or a subagent to answer; 'lens register' stores the answer.
            text = payload.render(args.name)
            if args.out:
                from pathlib import Path as _P
                _P(args.out).write_text(text, encoding="utf-8")
                print(f"payload → {args.out} ({len(text):,} chars; blocks "
                      + ", ".join(f"{k} {len(v):,}" for k, v in payload.blocks)
                      + "). No model call was made; answer block S's contract "
                      f"and 'lens register {args.name} {payload.file}"
                      + (f" --poem {payload.poem['n']}" if payload.poem else "")
                      + " --reply <json>', or re-run with --native.")
            else:
                print(text)
            return
        llm = api.LLMClient(_load_config(args))
        if not llm.enabled:
            raise SystemExit("--native needs the LLM enabled — without it, "
                             "'lens run' prints the payload for an external "
                             "(Claude) pass, then 'lens register'")
        try:
            result = lenses.run_lens(db, manuscript, session, args.name,
                                     payload.file, llm, payload=payload)
        except (LookupError, ValueError) as err:
            raise SystemExit(f"error: {err}")
        line = llm.stats_line()
    else:  # register — the door for externally produced findings
        if args.reply:
            from pathlib import Path as _P
            try:
                raw = _P(args.reply).read_text(encoding="utf-8")
            except OSError as err:
                raise SystemExit(f"error: cannot read --reply: {err}")
        else:
            raw = _stdin_text()
        try:
            payload = _json.loads(raw) if raw else None
        except _json.JSONDecodeError as err:
            raise SystemExit(f"invalid findings JSON on stdin: {err}")
        findings = (payload or {}).get("findings") \
            if isinstance(payload, dict) else payload
        if not isinstance(findings, list):
            raise SystemExit('lens register expects JSON on stdin: '
                             '{"findings": [{"quote": "...", '
                             '"note": "..."}]}')
        try:
            result = lenses.register_findings(db, manuscript, session,
                                              args.name, args.file,
                                              findings, poem=args.poem)
        except (LookupError, ValueError) as err:
            raise SystemExit(f"error: {err}")
        line = None
    print(f"Lens '{result['lens']}' on {result['file']}"
          + (f" — poem “{result['poem']}”" if result.get("poem") else "")
          + ": "
          f"{len(result['findings'])} finding(s)"
          + (f", {result['dropped_ungrounded']} ungrounded dropped"
             if result["dropped_ungrounded"] else "")
          + (f", {len(result['refused_targets'])} refused for naming a "
             "chapter the lens did not declare"
             if result.get("refused_targets") else "") + ".")
    for rt in result.get("refused_targets", []):
        print(ui.yellow(f"  refused: «{rt['quote']}» → {rt['target']}"))
    _lens_autopush(db, manuscript, args, result["file"],
                   len(result.get("edits_staged", [])))
    for i, row in enumerate(result["findings"], start=1):
        meta = _json.loads(row.get("metadata") or "{}")
        tag = " [edit staged]" if meta.get("edit_thread") else ""
        print(f"  [{i}] {row['suggestion']}{tag}")
        print(ui.dim(f"      {row['explanation']}"))
    for refusal in result.get("edits_refused", []):
        print(ui.yellow(f"  edit refused on «{refusal['quote']}» — "
                        f"{refusal['reason']} (the finding itself is "
                        f"kept)"))
    if result.get("edits_staged"):
        print(ui.dim(f"{len(result['edits_staged'])} edit(s) staged — "
                     f"'lens push {result['file']}' writes them into the "
                     f"Doc tab as <<old>>{{{{new}}}} forms; "
                     f"'lens resolve {result['file']}' reads the tab "
                     f"back. Ruling on a finding and settling its edit "
                     f"stay independent."))
    if result["findings"]:
        print(ui.dim("Verdicts: authorlm lens review <n> "
                     "--accept|--reject [--explain \"why\"]"))
    if line:
        print(ui.dim(line))


def cmd_export(args):
    from . import export as ex

    db = _open_db(args)
    manuscript = _manuscript(db, args)

    if args.action == "show":
        settings = ex.load_settings(manuscript)
        print(f"Export settings ({ex._settings_path(manuscript)}):")
        for key, hint in sorted(ex.SETTINGS_KEYS.items()):
            value = settings[key] or ui.dim("(default)")
            print(f"  {key} = {value}")
            print(ui.dim(f"      {hint}"))
        return

    if args.action == "set":
        if not args.key or args.value is None:
            raise SystemExit("usage: authorlm export set <key> <value>")
        try:
            settings = ex.set_setting(manuscript, args.key, args.value)
        except (LookupError, ValueError) as err:
            raise SystemExit(f"error: {err}") from None
        print(f"{args.key} = {settings[args.key]}")
        return

    if args.action == "doc-template":
        _export_doc_template(args, db, manuscript)
        return

    if args.action == "check":
        problems = ex.check_manuscript(manuscript)
        if not problems:
            print("Every region tag resolves and every math span "
                  "converts — the book is exportable.")
            return
        for problem in problems:
            print(ui.yellow(problem))
        raise SystemExit(1)

    if (args.as_doc or args.drive_id) and not args.upload:
        raise SystemExit(ui.yellow("--as-doc and --drive-id go with --upload"))
    if args.as_doc and args.action not in ("docx", "teleprompter"):
        raise SystemExit(ui.yellow("--as-doc converts a docx export to a "
                                   "Google Doc; this export is "
                                   f"{args.action}"))
    if args.force and not args.as_doc:
        raise SystemExit(ui.yellow("--force goes with --upload --as-doc"))
    if args.doc_name and not args.as_doc:
        raise SystemExit(ui.yellow("--doc-name goes with --upload --as-doc"))
    if args.as_of and args.action == "teleprompter":
        raise SystemExit(ui.yellow("--as-of goes with md, docx, epub and pdf"))
    if args.page and args.action == "teleprompter":
        raise SystemExit(ui.yellow("--page goes with md, docx, epub and pdf"))

    if args.action == "teleprompter":
        if not args.file:
            raise SystemExit(ui.yellow(
                "export teleprompter needs --file <file> — the monologue "
                "whose on-camera passages to collect"))
        from . import teleprompter

        try:
            result = teleprompter.export_teleprompter(
                manuscript, args.file, whole=args.whole)
        except (LookupError, ValueError) as err:
            raise SystemExit(ui.yellow(f"export failed: {err}"))
        print(f"Wrote {result['docx']} ({', '.join(result['passages'])}).")
        print(ui.dim(f"  plain text: {result['txt']}"))
        _export_upload(args, db, manuscript, result["docx"])
        return

    if args.action in ("graphics", "proofread"):
        _export_for_service(args, db, manuscript)
        return
    if args.action == "preflight":
        _export_preflight(args, db, manuscript)
        return

    import tempfile

    if args.as_of:
        _export_as_of(args, db, manuscript)
        return
    with tempfile.TemporaryDirectory(prefix="authorlm-doc-") as build:
        _export_build(args, db, manuscript,
                      Path(build) if args.as_doc else None)


def _export_preflight(args, db, manuscript: dict) -> None:
    """export preflight: the checks on a book before it is published
    (preflight.py). One line per check; exit 1 on any problem."""
    from . import export as ex
    from . import preflight

    for flag, given in (("--as-of", args.as_of), ("--upload", args.upload),
                        ("--watermark", args.watermark),
                        ("--notice", args.notice), ("--format", args.format),
                        ("--publishing-format", args.publishing_format),
                        ("--print-ready", args.print_ready),
                        ("--profile", args.profile),
                        ("--variant", args.variant)):
        if given:
            raise SystemExit(ui.yellow(
                f"{flag} does not go with export preflight: it checks the "
                "ebook as it would be sold"))
    doc_state = None
    try:
        from . import gdocs
        config = _load_config(args)
        service = gdocs.get_service(config, args.workspace, interactive=False)
        docs_service = gdocs.get_docs_service(config, args.workspace,
                                              interactive=False)

        def doc_state(name: str) -> str:
            return gdocs.doc_three_way(db, manuscript, name, service,
                                       docs_service)["state"]
    except Exception:  # noqa: BLE001 - no sign-in, no network: say so below
        doc_state = None
    chapters = [c for part in (args.chapters or [])
                for c in part.split(",") if c.strip()]
    try:
        added = [ex.parse_page(p) for p in args.page or []]
    except ValueError as err:
        raise SystemExit(ui.yellow(f"export failed: {err}"))
    result = preflight.run(db, manuscript, only=chapters or None,
                           file=args.file, added=added, doc_state=doc_state)
    if result["files"]:
        print(ui.dim(f"Checked: {', '.join(result['files'])}"))
    paint = {preflight.OK: ui.green, preflight.PROBLEM: ui.yellow,
             preflight.NOT_CHECKED: ui.dim}
    for check in result["checks"]:
        print(f"{check.name}: " + paint[check.state](check.state))
        for line in check.detail:
            print(f"  {line}")
    problems = sum(c.state == preflight.PROBLEM for c in result["checks"])
    skipped = sum(c.state == preflight.NOT_CHECKED for c in result["checks"])
    if result["epub"]:
        print(ui.dim(f"Built: {result['epub']}"))
    print(f"{problems} problem(s), {skipped} not checked.")
    if result["failed"]:
        raise SystemExit(1)


def _export_for_service(args, db, manuscript: dict) -> None:
    """export graphics | proofread: a designer's package of pictures, or
    a proofreader's Word copy with its style sheet (service_exports.py)."""
    from . import export as ex
    from . import service_exports as service

    for flag, given in (("--as-of", args.as_of), ("--as-doc", args.as_doc),
                        ("--notice", args.notice),
                        ("--print-ready", args.print_ready),
                        ("--profile", args.profile)):
        if given:
            raise SystemExit(ui.yellow(
                f"{flag} does not go with export {args.action}"))
    graphics = args.action == "graphics"
    if graphics:
        for flag, given in (("--watermark", args.watermark),
                            ("--format", args.format),
                            ("--publishing-format", args.publishing_format),
                            ("--variant", args.variant)):
            if given:
                raise SystemExit(ui.yellow(
                    f"{flag} does not go with export graphics: the package "
                    "holds the pictures as they are stored"))
    chapters = [c for part in (args.chapters or [])
                for c in part.split(",") if c.strip()]
    try:
        added = [ex.parse_page(p) for p in args.page or []]
        if graphics:
            result = service.export_graphics(
                manuscript, only=chapters or None, file=args.file, added=added)
        else:
            result = service.export_proofread(
                db, manuscript, only=chapters or None, file=args.file,
                added=added, variant=args.variant, watermark=args.watermark,
                docx_format=args.format,
                publishing_format=args.publishing_format)
    except (RuntimeError, LookupError, ValueError) as err:
        raise SystemExit(ui.yellow(f"export failed: {err}"))
    if graphics:
        print(f"Wrote {result['zip']}.")
        print(ui.dim(f"  {result['pictures']} picture(s)"
                     + (" and the cover" if result["cover"] else "")
                     + ", with contents.md describing each"))
        written = result["zip"]
    else:
        print(f"Wrote {result['docx']}.")
        print(f"Wrote {result['style_sheet']}.")
        if result["notes"]:
            print(ui.dim(f"  with your notes from {result['notes']}"))
        else:
            print(ui.dim("  style sheet: measured from the text only. Your own "
                         f"notes for the proofreader go in {result['notes_path']}"
                         " (you write it); run this again to include them"))
        written = result["docx"]
    if chapters or args.page:
        print(ui.dim(f"  chapters: {', '.join(result['files'])}"))
    for warning in result["warnings"]:
        print(ui.yellow(f"warning: {warning}"))
    _export_upload(args, db, manuscript, written)
    if args.upload and not graphics:
        _export_upload(args, db, manuscript, result["style_sheet"])


def _export_as_of(args, db, manuscript: dict) -> None:
    """--as-of DAY: the same export, of the manuscript as it stood when
    that day ended (as_of.py), written beside today's under a dated name."""
    import datetime
    import tempfile

    from . import as_of
    from . import export as ex

    try:
        day = datetime.date.fromisoformat(args.as_of)
    except ValueError:
        raise SystemExit(ui.yellow(f"--as-of takes a day as YYYY-MM-DD, "
                                   f"not {args.as_of!r}"))
    try:
        past = as_of.manuscript_as_of(db, manuscript, day)
    except LookupError as err:
        raise SystemExit(ui.yellow(f"export failed: {err}"))

    def local(moment: str) -> str:
        return (datetime.datetime.fromisoformat(moment.replace("Z", "+00:00"))
                .astimezone().strftime("%Y-%m-%d %H:%M %Z"))

    print(f"{manuscript['name']} as of {day.isoformat()}: version "
          f"{past.version_no}, recorded {local(past.recorded_at)}, "
          f"{len(past.files)} file(s) in its table of contents.")
    if past.next_version_at:
        print(ui.dim(f"  next version recorded {local(past.next_version_at)}"
                     f"; Google Doc edits made by {day.isoformat()} but pulled "
                     "only then are not in this one"))
    for name in past.missing:
        print(ui.yellow(f"warning: the table of contents listed {name}, "
                        "which that version does not hold; left out"))
    if args.as_doc and not args.doc_name:
        title = ex.load_settings(manuscript)["title"].strip() \
            or manuscript["name"]
        args.doc_name = f"{title} as of {day.isoformat()}"
    with tempfile.TemporaryDirectory(prefix="authorlm-as-of-") as folder, \
            tempfile.TemporaryDirectory(prefix="authorlm-doc-") as build:
        as_of.write_folder(past, Path(manuscript["path"]), Path(folder))
        _export_build(args, db, {**manuscript, "path": folder},
                      Path(build) if args.as_doc else None,
                      live_manuscript=manuscript, day=day)


def _export_build(args, db, manuscript: dict, doc_build: Path | None,
                  live_manuscript: dict | None = None,
                  day=None) -> None:
    """Write one md, docx, epub or pdf, say what was written, upload it.
    With `day` (`--as-of`), `manuscript` is the past one in a scratch
    folder: what it wrote moves into `live_manuscript`'s _exports/ under a
    dated name, and the upload is recorded against `live_manuscript`."""
    from . import export as ex

    try:
        chapters = [c for part in (args.chapters or [])
                    for c in part.split(",") if c.strip()]
        result = ex.export_published(db, manuscript, fmt=args.action,
                                     variant=args.variant,
                                     only=chapters or None,
                                     print_ready=args.print_ready,
                                     profile=args.profile,
                                     file=args.file,
                                     notice=args.notice,
                                     watermark=args.watermark,
                                     docx_format=args.format,
                                     publishing_format=args.publishing_format,
                                     added=[ex.parse_page(p)
                                            for p in args.page or []],
                                     doc_build=doc_build)
    except (RuntimeError, LookupError, ValueError) as err:
        raise SystemExit(ui.yellow(f"export failed: {err}"))
    if day is not None:
        import shutil

        from . import as_of

        live_exports = Path(live_manuscript["path"]) / ex.EXPORT_DIR
        live_exports.mkdir(exist_ok=True)
        for key in ("markdown", args.action):
            if key in result and Path(result[key]).is_file():
                moved = live_exports / as_of.dated_name(
                    Path(result[key]).name, day)
                shutil.move(result[key], moved)
                result[key] = str(moved)
        manuscript = live_manuscript
    print(f"Wrote {result['markdown']} (variant: {result['variant']}).")
    if result.get("publishing_format"):
        print(ui.dim(f"  publishing format: {result['publishing_format']}"))
    if args.action == "pdf":
        print(ui.dim(f"  mode: {result['mode']}"))
        if result.get("pages"):
            print(ui.dim(f"  pages: {result['pages']}  "
                         f"geometry: {result.get('geometry', '')}"))
    if chapters or args.page:
        print(ui.dim(f"  chapters: {', '.join(result['files'])}"))
    if args.action in result:
        print(f"Wrote {result[args.action]}.")
    for warning in result["warnings"]:
        print(ui.yellow(f"warning: {warning}"))
    _export_upload(args, db, manuscript,
                   result.get(args.action) or result["markdown"],
                   result.get("doc_pages"), result.get("doc_build"))
    if args.as_doc and args.publishing_format:
        print(ui.dim("  one tab: a publishing format lays out one continuous "
                     "manuscript, with a page-numbered header"))


def _export_doc_template(args, db, manuscript: dict) -> None:
    import tempfile

    from . import drive_upload, gdocs

    config = _load_config(args)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            made = drive_upload.doc_template(
                manuscript, db,
                gdocs.get_service(config, args.workspace, interactive=False),
                gdocs.get_docs_service(config, args.workspace,
                                       interactive=False), Path(tmp))
    except ImportError:
        raise SystemExit(ui.yellow("the template needs Pillow: "
                                   "pip install pillow"))
    except (ValueError, RuntimeError) as err:
        raise SystemExit(ui.yellow(f"export doc-template failed: {err}"))
    print(f"{'Made' if made['created'] else 'Template'}: {made['url']}")
    print(f"  tabs ready: {made['tabs']}")
    print(ui.dim("  A watermarked Google Doc export is a copy of it, so it "
                 "needs a tab for each file you export. To add one: open it, "
                 "then Tab 1 > ⋮ > Duplicate (Google's API cannot). Run this "
                 "again to count them."))


def _export_upload(args, db, manuscript: dict, path: str,
                   pages: list | None = None,
                   doc_build: str | None = None) -> None:
    """--upload: the written file to the author's Drive, replaced in
    place on every later upload of the same output."""
    if not args.upload:
        return
    from . import drive_upload
    from . import gdocs

    docs_service = None
    try:
        service = gdocs.get_service(_load_config(args), args.workspace,
                                    interactive=False)
        if args.as_doc:
            docs_service = gdocs.get_docs_service(
                _load_config(args), args.workspace, interactive=False)
    except ValueError as err:
        raise SystemExit(ui.yellow(
            f"upload skipped: {err} — 'authorlm doc auth' renews the "
            "Google token (it opens a consent page); the export itself "
            "is written"))
    try:
        if args.as_doc:
            up = drive_upload.upload_doc(
                db, manuscript, Path(path), service, docs_service,
                pages=pages, doc_build=doc_build, watermark=args.watermark,
                drive_id=args.drive_id, force=args.force,
                name=args.doc_name)
        else:
            up = drive_upload.upload_export(db, manuscript, Path(path),
                                            service, drive_id=args.drive_id)
    except (ValueError, RuntimeError) as err:
        raise SystemExit(ui.yellow(f"upload failed: {err}"))
    verb = "Uploaded" if up["created"] else "Replaced"
    print(f"{verb} on Drive: {up['url']}")
    for depth, title in up.get("tabs", []):
        print(ui.dim(f"  tab: {'  ' * depth}{title}"))
    for note in up.get("notes", []):
        print(ui.yellow(f"warning: {note}"))


# The audio actions that spend or send: they preview unless --live.
AUDIO_LIVE_ACTIONS = ("audition", "dictionary", "generate", "retake", "say")


def cmd_audio(args):
    """The audiobook verbs (docs/audiobook-pipeline-design.md §11)."""
    from . import audio

    if args.live and args.dry_run:
        raise SystemExit("error: --live goes ahead and --dry-run previews. "
                         "Rerun with one of them.")
    if args.live and args.action not in AUDIO_LIVE_ACTIONS:
        raise SystemExit(f"error: audio {args.action} takes no --live; only "
                         f"{', '.join(AUDIO_LIVE_ACTIONS)} do. "
                         "Rerun without it.")
    if args.dry_run and args.action not in (*AUDIO_LIVE_ACTIONS, "edges"):
        raise SystemExit(f"error: audio {args.action} takes no --dry-run; only "
                         f"{', '.join(AUDIO_LIVE_ACTIONS)} do. "
                         "Rerun without it.")
    db = _open_db(args)
    manuscript = _manuscript(db, args)
    rest = list(args.rest or [])
    try:
        if args.action == "init":
            result = audio.init(
                manuscript, compiled=bool(api.outside_callers(db, manuscript)))
            for path in result["written"]:
                print(f"Wrote {path}.")
            for path in result["unchanged"]:
                print(f"Kept {path} unchanged.")
            print(ui.dim("  Both files are yours: AuthorLM reads them and never "
                         "rewrites them (audio cast set writes one row)."))
            return

        if args.action == "export":
            chapters = [c for part in (args.chapters or [])
                        for c in part.split(",") if c.strip()]
            result = audio.export(db, manuscript, only=chapters or None,
                                  resolve_dictionary=not args.offline)
            for path in result["written"]:
                print(f"Wrote {path}.")
            if result["unchanged"]:
                print(ui.dim(f"  unchanged: {len(result['unchanged'])} file(s)"))
            print(ui.dim(f"  {len(result['chapters'])} chapter(s), "
                         f"{result['sections']} speech section(s), "
                         f"{result['characters']:,} characters"))
            for note in result.get("notes", []):
                print(ui.dim(f"  {note}"))
            for warning in result["warnings"]:
                print(ui.yellow(f"warning: {warning}"))
            return

        if args.action == "check":
            report = audio.check(db, manuscript)
            for problem in report["problems"]:
                print(ui.yellow(f"✗ {problem}"))
            for warning in report["warnings"]:
                print(ui.dim(f"  ! {warning}"))
            if report["state"]:
                print(f"Generated at {report.get('quality', '')} "
                      "(audiostation's state, read-only):")
                for stem, s in report["state"].items():
                    mark = "stitched" if s["stitched"] else "not stitched"
                    print(f"  {stem}: {s['generated']}/{s['total']} sections, "
                          f"{mark}")
            if report["ready"]:
                print(ui.green("The audiobook's sources are ready. "
                               "audiostation's ACX audit is the last gate."))
            else:
                raise SystemExit(1)

        if args.action == "voices":
            client = audio.ElevenLabs(audio.api_key())
            result = audio.voices_gallery(manuscript, client,
                                          search=args.search or "",
                                          library=args.library,
                                          limit=args.limit)
            for v in result["voices"]:
                labels = ", ".join(f"{k}: {val}" for k, val in
                                   (v.get("labels") or {}).items() if val)
                print(f"  {v['name']}  {v['voice_id']}"
                      + (f"  — {labels}" if labels else ""))
            print(f"{result['clips']} preview clip(s) → {result['page']}"
                  "  ← publish this as an artifact")
            return

        if args.action == "audition":
            if not args.cast:
                raise SystemExit("usage: audio audition --cast KEY,KEY "
                                 "(--text … | --file F --paragraphs N-M)")
            if args.text:
                text = args.text
            elif args.file and args.paragraphs:
                text = audio.audition_text(manuscript, args.file,
                                           args.paragraphs)
            else:
                raise SystemExit("give --text, or --file F --paragraphs N-M")
            candidates = [c.strip() for c in args.cast.split(",") if c.strip()]
            chars = len(audio.normalize(text)) * len(candidates)
            print(f"This audition spends about {chars:,} ElevenLabs "
                  f"characters ({len(candidates)} voice(s) × "
                  f"{len(audio.normalize(text)):,}).")
            if not args.live:
                print("Nothing rendered. Rerun with --live to spend them.")
                return
            overrides = {"stability": args.stability,
                         "similarity": args.similarity, "speed": args.speed,
                         "model": args.model}
            client = audio.ElevenLabs(audio.api_key())
            result = audio.audition(manuscript, client, candidates, text,
                                    overrides=overrides,
                                    quality=args.quality,
                                    label=args.label or "")
            for clip in result["clips"]:
                print(f"  {clip['cast']}: {clip['path']}")
            print(f"{result['characters']:,} characters → {result['page']}"
                  "  ← publish this as an artifact")
            return

        if args.action == "cast":
            if len(rest) < 2 or rest[0] != "set":
                raise SystemExit("usage: audio cast set <key> --voice-id ID "
                                 "[--voice NAME --model M --stability S "
                                 "--similarity S --speed S --note N]")
            key = rest[1]
            if not args.voice_id:
                raise SystemExit("audio cast set needs --voice-id")
            root = audio.audio_dir(manuscript)
            path = root / audio.CAST_FILENAME
            text = path.read_text(encoding="utf-8") if path.exists() else ""
            existing, _w = parse_cast(text)
            row = next((r for r in existing if r["key"] == key), {})
            new = {"key": key,
                   "voice": args.voice if args.voice is not None else row.get("voice", ""),
                   "voice_id": args.voice_id,
                   "model": args.model if args.model is not None else row.get("model", ""),
                   "stability": (f"{args.stability:g}" if args.stability is not None
                                 else row.get("stability", "")),
                   "similarity": (f"{args.similarity:g}" if args.similarity is not None
                                  else row.get("similarity", "")),
                   "speed": (f"{args.speed:g}" if args.speed is not None
                             else row.get("speed", "")),
                   "note": args.note if args.note is not None else row.get("note", "")}
            root.mkdir(parents=True, exist_ok=True)
            path.write_text(audio.set_cast_row(text, new), encoding="utf-8")
            print(f"{'Updated' if row else 'Added'} cast '{key}' in "
                  f"{path.relative_to(Path(manuscript['path']))}.")
            return

        if args.action == "say":
            if not rest:
                raise SystemExit("usage: audio say <term> [--say S[,S…]] "
                                 "[--cast KEY] [--file F] [--dictionary] "
                                 "[--settle] [--no-play] [--dry-run | --live]")
            term = " ".join(rest)
            says = [s.strip() for s in (args.say or "").split(",") if s.strip()]
            if args.settle and len(says) != 1:
                raise SystemExit("--settle needs exactly one --say")
            if not args.live:
                plan = audio.say_plan(manuscript, term, says=says or None,
                                      cast_key=args.cast, file=args.file,
                                      use_dictionary=args.dictionary)
                ctx = plan["context"]
                print(f"{term} is said by {ctx['cast']} in {ctx['file']}: "
                      f"«{ctx['sentence'][:120]}»")
                print(f"This say spends about {plan['characters']:,} ElevenLabs "
                      f"characters ({len(plan['clips'])} clip(s)).")
                print("Nothing rendered"
                      + (" and nothing settled" if args.settle else "")
                      + ". Rerun with --live to spend them.")
                return
            client = audio.ElevenLabs(audio.api_key())
            result = audio.say(manuscript, client, term, says=says or None,
                               cast_key=args.cast, file=args.file,
                               use_dictionary=args.dictionary,
                               quality=args.quality)
            ctx = result["context"]
            print(f"{term} is said by {ctx['cast']} in {ctx['file']}: "
                  f"«{ctx['sentence'][:120]}»")
            for clip in result["clips"]:
                print(f"  {clip['say'] or '(dictionary)'}: {clip['path']}")
                if not args.no_play and sys.platform == "darwin":
                    import subprocess
                    subprocess.run(["afplay", clip["path"]], check=False)
            print(f"{result['characters']} characters → {result['page']}")
            if args.settle:
                done = audio.settle_say(manuscript, term, says[0], args.note)
                print(f"{'Added' if done['added'] else 'Updated'} "
                      f"'{done['term']}' → {done['say']} in "
                      f"{Path(done['path']).name}. Next: 'audio dictionary "
                      f"push', then 'audio export'.")
            elif says:
                print(ui.dim(f"  to keep one: audio say {term} --say \"…\" "
                             "--settle --live   (writes the pronunciations.md row)"))
            return

        if args.action == "dictionary":
            if rest[:1] != ["push"]:
                raise SystemExit("usage: audio dictionary push [--dry-run | --live]")
            client = audio.ElevenLabs(audio.api_key())
            plan = audio.dictionary_plan(manuscript, client)
            for line in audio.describe_plan(plan):
                print(line)
            if not (plan["create"] or plan["add"] or plan["change"] or plan["remove"]):
                print(ui.green("Nothing to push."))
                return
            if not args.live:
                print("Nothing pushed. Rerun with --live to apply this plan.")
                return
            result = audio.dictionary_apply(plan, client)
            print(f"Dictionary {result['id']} at version "
                  f"{result['version_id']}: {result['added']} added, "
                  f"{result['changed']} changed, "
                  f"{result.get('removed', 0)} removed"
                  + (" (created)" if result["created"] else "") + ".")
            print(ui.dim("  Run 'audio export' to write the new version "
                         "into audiobook.json."))
            return
        if args.action in ("generate", "retake"):
            from . import generation
            if not rest:
                raise SystemExit(f"usage: audio {args.action} <chapter> "
                                 "(-p 12,14-16 | --remaining) [--dry-run | --live]")
            stem = rest[0]
            retake = args.action == "retake"
            if retake and not args.paragraphs:
                raise SystemExit("usage: audio retake <chapter> -p 12[,14-16] "
                                 "[--dry-run | --live]")
            shown: list[str] = []

            def progress(line: str) -> None:
                print(ui.dim(f"  rendering {line}"))
            result = generation.generate(
                manuscript, stem, spec=args.paragraphs,
                remaining=args.remaining, retake=retake,
                dry_run=not args.live, progress=progress)
            for p in result["skipped"]:
                shown.append(f"  ¶ {p['ordinal']} already has a take — "
                             f"'audio retake {stem} -p {p['ordinal']} --live' re-renders it")
            if not result["planned"]:
                print("\n".join(shown) if shown else
                      f"{stem}: nothing to render.")
                return
            verb = "re-render" if retake else "render"
            planned = ", ".join(str(p["ordinal"]) for p in result["planned"])
            print(f"{stem} ¶ {planned}: {len(result['planned'])} paragraph(s), "
                  f"{sum(p['characters'] for p in result['planned']):,} characters"
                  f" at {result['quality']}")
            for line in shown:
                print(line)
            if result["dry_run"]:
                print(f"Nothing {verb}ed. Rerun with --live to spend them.")
                return
            for r in result["rendered"]:
                print(f"  ¶ {r['ordinal']} {r['id'][:8]}… {r['characters']:,} chars"
                      f" · request {(r['requestId'] or '?')[:10]}")
                if (r.get("edges") or {}).get("endsSounding"):
                    print(ui.yellow(f"  ! ¶ {r['ordinal']} ends mid-sound (cut off): "
                                    "listen, and retake it if a word is clipped"))
            acct = result["account"]
            print(f"spent {result['characters']:,} characters"
                  + (f" · {acct['remaining']:,} remaining on the account"
                     if acct else ""))
            return

        if args.action == "preview":
            from . import generation
            if not rest and not args.all:
                raise SystemExit("usage: audio preview <chapter> [-p 12,14-16] "
                                 "| --all  [--rebuild]")
            result = generation.preview(
                manuscript, None if args.all else rest[0], spec=args.paragraphs,
                rebuild=args.rebuild, progress=lambda m: print(ui.dim(f"  {m}")))
            for err in result["errors"]:
                print(ui.yellow(f"  ! {err}"))
            chars = sum(r["characters"] for r in result["rendered"])
            print(f"{len(result['rendered'])} preview(s) rendered with "
                  f"{result['voice']} at {result['rate']} wpm ({chars:,} characters)"
                  f" · {result['kept']} already there"
                  + (f" · {result['swept']} swept" if result["swept"] else ""))
            return

        if args.action == "serve":
            from .audiobook_server import run
            run(args.workspace, manuscript["name"], host=args.host,
                port=args.port, open_browser=not args.no_open)
            return

        if args.action == "edges":
            from . import generation
            if not rest and not args.all:
                raise SystemExit("usage: audio edges <chapter> | --all  [--dry-run]")
            result = generation.clean_edges(
                manuscript, None if args.all else rest[0], dry_run=args.dry_run,
                progress=None if args.dry_run else (lambda m: print(ui.dim(f"  {m}"))))
            blips = [c for c in result["cleaned"] if c["blipMs"]]
            sounding = result["sounding"]
            verb = "would clean" if result["dry_run"] else "cleaned"
            print(f"{verb} {len(result['cleaned'])} take(s) · {len(blips)} end blip(s) "
                  f"cut · {result['already']} already clean")
            for c in blips:
                print(f"  {c['stem']} ¶ {c['ordinal']}: {c['blipMs']} ms blip, "
                      f"{c['trimmedSecs']:.2f} s off the end")
            for c in sounding:
                print(ui.yellow(f"  ! {c['stem']} ¶ {c['ordinal']} ends mid-sound "
                                f"(cut off): listen, and retake it if a word is clipped"))
            for f in result["failed"]:
                print(ui.yellow(f"  ! {f['stem']} ¶ {f['ordinal']}: {f['error']}"))
            if result["dry_run"]:
                print("Nothing written. Rerun without --dry-run to clean them (free).")
            return

        if args.action == "stitch":
            from . import generation
            if not rest:
                raise SystemExit("usage: audio stitch <chapter> [--preview [--json]]")
            if args.preview:
                result = generation.stitch_preview(
                    manuscript, rest[0],
                    progress=None if args.json else (lambda m: print(ui.dim(f"  {m}"))))
                if args.json:
                    import json as _json
                    print(_json.dumps(result))
                else:
                    print(result["path"])
                return
            result = generation.stitch(manuscript, rest[0],
                                       progress=lambda m: print(ui.dim(f"  {m}")))
            dur = result["durationSecs"]
            mins = f" · {int(dur // 60)}:{int(dur % 60):02d}" if dur else ""
            print(f"{result['stem']}: {result['segments']} segments → "
                  f"{result['rel']}{mins}")
            return

        if args.action == "status":
            from . import generation
            report = generation.status(manuscript, rest[0] if rest else None,
                                       find=args.find)
            for line in generation.describe_status(report, verbose=args.verbose):
                print(line)
            if args.find and not report["find"]:
                print(ui.dim(f"  no paragraph contains «{args.find}»"))
            return

    except (audio.AudioError, LookupError, RuntimeError) as err:
        raise SystemExit(ui.yellow(f"audio {args.action}: {err}"))


def cmd_audiostation(args):
    """Open audiostation on the manuscript's `_audio/` folder."""
    import subprocess

    from . import audio

    db = _open_db(args)
    manuscript = _manuscript(db, args)
    try:
        launch = audio.audiostation_launch(manuscript)
    except audio.AudioError as err:
        raise SystemExit(ui.yellow(f"audiostation: {err}"))
    if args.dry_run:
        print(" ".join(launch["argv"]) + (f"   (in {launch['cwd']})"
                                          if launch["cwd"] else ""))
        return
    if launch["mode"] == "dev":
        print(ui.dim("No built audiostation found — starting the dev server "
                     "(the first run compiles for a few minutes)."))
    try:
        subprocess.Popen(launch["argv"], cwd=launch["cwd"],
                         stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL if launch["mode"] != "dev"
                         else None,
                         stderr=subprocess.DEVNULL if launch["mode"] != "dev"
                         else None,
                         start_new_session=True)
    except OSError as err:
        raise SystemExit(ui.yellow(f"audiostation: could not start "
                                   f"{launch['argv'][0]}: {err}"))
    print(f"audiostation ({launch['mode']}) → {launch['dir']}")


# Verbs that send an LLM prompt announce it in --help and point at the
# registry, so the words shaping the model are always one command away.
#
# Module level so the suite can iterate the REAL set. It lived inside the
# parser builder, and the test that asserts the note is present listed
# five of these by hand — so a new LLM verb was unchecked by
# construction.
LLM_VERBS = {"ask", "extract", "intent", "guide", "review",
             "analyze", "lens", "sweep", "illus", "summarize", "doc",
             "belief", "critique", "triage-app", "workbench",
             # `filter run --native` is the filter pass's one call, and
             # it is off by default — the verb still announces the prompt
             # it would send, because the CHAT path drafts under exactly
             # those rules.
             "filter",
             # `interlocutor run` makes no call either — a subagent reads
             # the payload — and announces the prompt for the same reason.
             "interlocutor",
             # `write draft` is the write path's one LLM call.
             "write"}


def cmd_interlocutor(args):
    from pathlib import Path as _Path

    from . import interlocutor as il

    db = _open_db(args)
    manuscript = _manuscript(db, args)

    try:
        if args.action == "add":
            text = _stdin_text()
            if not args.name or not text:
                raise SystemExit("usage: authorlm interlocutor add <name>  "
                                 "(the artifact — front matter and prose — "
                                 "on stdin)")
            path, meta = il.add_interlocutor(manuscript, args.name, text)
            print(f"Interlocutor '{args.name}' ratified → {path}")
            print(ui.dim(f"  {len(meta['terms'])} term(s); engaged: "
                         f"{', '.join(meta['engaged']) or 'none'}; position: "
                         f"{', '.join(meta['position']) or 'none'}"))
            return

        if args.action == "show":
            if not args.name:
                raise SystemExit("usage: authorlm interlocutor show <name>")
            path = il._path(manuscript, args.name)
            if not path.is_file():
                raise SystemExit(f"error: no interlocutor '{args.name}' "
                                 "('interlocutor list' shows them).")
            print(ui.bold(f"Interlocutor '{args.name}' — {path}"))
            print(path.read_text(encoding="utf-8").rstrip())
            return

        if args.action == "list":
            rows = il.list_interlocutors(manuscript)
            if not rows:
                print("No interlocutors defined. Create one: authorlm "
                      "interlocutor add <name>  (artifact on stdin)")
            for row in rows:
                extra = []
                if row["engaged"]:
                    extra.append(f"engaged: {', '.join(row['engaged'])}")
                if row["position"]:
                    extra.append(f"position: {', '.join(row['position'])}")
                tail = f" — {'; '.join(extra)}" if extra else ""
                print(f"  {row['name']}: {row['summary']} "
                      f"({row['terms']} terms){tail}")
            return

        if args.action == "draft":
            if not args.name or not args.out:
                raise SystemExit("usage: authorlm interlocutor draft <name> "
                                 "--engaged <essay> --out <payload>")
            result = il.build_draft_payload(db, manuscript, args.name,
                                            args.engaged, _Path(args.out))
            print(f"Draft payload for '{args.name}' → {result['out']} "
                  f"({result['size']:,} chars). No model call.")
            print(ui.dim(f"A subagent writes the artifact to "
                         f"{result['artifact_path']}; the author reads it; "
                         f"then 'interlocutor add {args.name}' with it on "
                         "stdin."))
            return

        if args.action == "run":
            if not args.name or not args.out:
                raise SystemExit("usage: authorlm interlocutor run <name> "
                                 "[--file <chapter>]... [--engaged <essay>]"
                                 "... [--position <essay>]... --out <payload>")
            result = il.build_payload(db, manuscript, args.name,
                                      args.file or None, args.engaged,
                                      args.position, _Path(args.out),
                                      max_terms=args.max_terms,
                                      max_per_term=args.max_per_term,
                                      seed=args.seed)
            print(f"Payload for '{args.name}' → {result['out']} "
                  f"({result['size']:,} chars; scope: {result['scope']}; "
                  f"{len(result['all_hits'])} unit(s) mention a term, "
                  f"{len(result['hits'])} shown — "
                  f"{len(result['sampled_terms'])} of "
                  f"{len(result['all_terms'])} term(s), seed "
                  f"{result['seed']}). No model call.")
            print(ui.dim(f"  carried whole — position: "
                         f"{', '.join(result['position']) or 'none'}; "
                         f"engaged: {', '.join(result['engaged']) or 'none'}"))
            print(ui.dim(f"A subagent writes {result['report_path']} and "
                         f"{result['manifest_path']}; then 'interlocutor "
                         f"import {args.name} {result['out']}'."))
            return

        # import
        if not args.name or not args.target:
            raise SystemExit("usage: authorlm interlocutor import <name> "
                             "<payload>")
        result = il.import_run(db, manuscript, args.name, _Path(args.target))
        v = result["verdicts"]
        kept_m = sum(1 for f in result["kept"]
                     if f["kind"] == "misattribution")
        print(f"Interlocutor '{args.name}': {sum(v.values())} objection(s) "
              f"kept (addressed {v['addressed']}, partial {v['partial']}, "
              f"unaddressed {v['unaddressed']}), {kept_m} "
              f"misattribution(s); {len(result['dropped'])} finding(s) and "
              f"{len(result['items_dropped'])} manifest item(s) dropped at "
              "the gate.")
        for d in result["dropped"]:
            print(ui.dim(f"  dropped {d['id']} {d['title']}: {d['reason']}"))
        for d in result["items_dropped"]:
            print(ui.dim(f"  dropped item {d['unit'][:40]!r}: {d['reason']}"))
        imp = result["imported"]
        print(f"Report → {result['report']}\nManifest → {result['manifest']}")
        print(f"Imported {imp['intents']} proposed intent(s) "
              f"({imp['skipped']} already present, skipped).")
        for dup in imp.get("duplicates", []):
            print(ui.dim(f"  duplicate: {dup['unit']} restates "
                         f"{dup['existing_id']} ({dup['status']}, from "
                         f"'{dup['source']}') — skipped, verdict stands"))
        for err in imp.get("errors", []):
            print(ui.yellow(f"warning: {err}"))
        if imp["intents"]:
            print(ui.dim("Nothing is law yet — triage with 'critique triage "
                         f"--scope <essay>' or list_critique_items."))
    except (il.InterlocutorError, LookupError) as err:
        raise SystemExit(f"error: {err}")


def _through_workflow(db, manuscript: dict, essay: str, road: str,
                      name: str = "", reason: str | None = None,
                      new: bool = False) -> dict:
    """A retired road's entry point (workflow/roads.py, §11.9 Q2): open
    only with a skip of one sentence of reason, or one given before for
    this road and name on the open instance; otherwise stop and say how to
    start or continue the workflow. Checks and writes nothing: the verb
    runs its own checks next, and `_record_road` records the skip after
    them, so a mistyped name or file leaves no trace on the workflow."""
    from .workflow import roads

    try:
        return roads.enter(db, manuscript, essay, road, name=name,
                           reason=reason, dry_run=True, new=new)
    except roads.SentToWorkflow as err:
        raise SystemExit(str(err))
    except (LookupError, ValueError) as err:
        raise SystemExit(f"error: {err}")


def _record_road(db, manuscript: dict, plan: dict) -> dict:
    """Record the skip `_through_workflow` planned, once the verb's own
    checks have passed, and say so."""
    from .workflow import roads

    out = roads.record(db, manuscript, plan)
    inst = out["instance"]
    if out["how"] == "skip":
        started = out["decision"]["detail"].get("instance_started")
        print(ui.dim(
            f"Outside the workflow: skip recorded on {inst['id']} "
            f"({inst['kind']} #{inst['number']}, at {inst['step']}"
            + ("; started for this skip" if started else "")
            + f"): {out['decision']['reason']}"))
    elif out["how"] == "skipped-before":
        print(ui.dim(f"Outside the workflow, as skipped on {inst['id']}: "
                     f"{out['decision']['reason']}"))
    # This run works on the file as it is, without the workflow's rulings
    # not yet landed (workflow/attention.py).
    from .workflow import attention

    for line in attention.notes(db, manuscript, [inst["file"]])[:-1]:
        print(ui.dim(f"  {line}"))
    return out


def _stdin_text() -> str | None:
    """Piped stdin, or None on a TTY / when empty. Prose and plan JSON
    arrive this way — multi-paragraph text as an argument is a quoting
    disaster; heredocs are the natural idiom."""
    if sys.stdin.isatty():
        return None
    text = sys.stdin.read()
    return text if text.strip() else None


def _print_beat_collect(report: dict) -> None:
    """The compact per-beat collect summary (the anti-pattern is the full
    dump: gaps_before/after alone ran to ~68KB in the first manual trial)."""
    if report.get("unchanged"):
        return
    print(f"Collected v{report['version_no']} — "
          f"{len(report['transitions'])} transition(s).")
    for node in report.get("realized", []):
        print(f"Concept realized: '{node['name']}'.")
    new_gaps = report.get("gaps_new", [])
    if new_gaps:
        print(ui.yellow("New prerequisite gap(s): " + "; ".join(
            f"'{g['second']}' needs '{g['first']}'" for g in new_gaps)))
    resolved = report.get("gaps_resolved", [])
    if resolved:
        print(ui.green(f"{len(resolved)} prerequisite gap(s) resolved."))


def _print_beat_spec(beat: dict, label: str = "Beat") -> None:
    parts = [f"n={beat['n']}"]
    if beat.get("role"):
        parts.append(beat["role"])
    if beat.get("concepts"):
        parts.append("concepts: " + ", ".join(beat["concepts"]))
    if beat.get("budget"):
        parts.append(f"budget ~{beat['budget']}")
    print(f"{label} [{' | '.join(parts)}]" +
          (f": {beat['notes']}" if beat.get("notes") else ""))


def _print_brief(brief: str | None) -> None:
    if not brief:
        return
    print()
    print(ui.bold("BRIEF — the author's, verbatim:"))
    print(brief)


def _digest_counts(digest: dict) -> str:
    return (f"{len(digest.get('points', []))} point(s), "
            f"{len(digest.get('examples', []))} example(s), "
            f"{len(digest.get('references', []))} reference(s), "
            f"{len(digest.get('inconsistencies', []))} inconsistency(ies)")


def _print_accounting(accounting: dict | None) -> None:
    """The running removal tally (design §13.2). Yellow whenever anything
    is unaccounted, on every surface that shows it — the report at
    `write complete` must never be the first time the author sees it."""
    if not accounting:
        return
    unaccounted = accounting["unaccounted"]
    line = (f"Accounting: {len(accounting['kept'])} kept, "
            f"{len(accounting['removed'])} removed, "
            f"{len(unaccounted)} UNACCOUNTED"
            + (f" ({', '.join(unaccounted)})" if unaccounted else "") + ".")
    print(ui.yellow(line) if unaccounted else line)


def _print_marker_warning(result: dict, file: str) -> None:
    """The mid-rewrite marker survived inside text the author has edited.
    Reported, never repaired: it is their file and their words now."""
    from . import api

    if not result.get("marker_present"):
        return
    print(ui.yellow(
        f"{file} still contains the mid-rewrite marker "
        f"'{api.MARKER}' inside text you have edited. It is never part of "
        "a finished essay — delete that line before this essay is "
        "published (nothing here will remove it for you)."))


def _print_drafting_context(text: str) -> None:
    """The L1 book-frame (summaries.drafting_context). Printed verbatim —
    it is the drafting payload, and the skill reads it out of this
    output. Every line the reader must not skim past (a stale, missing
    or deprecated summary; a summary that quietly dropped a paragraph)
    arrives already prefixed by summaries.WARN_PREFIX, so one branch
    colours them all."""
    from . import summaries as sums

    print()
    for line in text.splitlines():
        if line.startswith(sums.WARN_PREFIX):
            print(ui.yellow(line))
        elif line.startswith(("DRAFTING CONTEXT", "BEFORE —", "AFTER —")):
            print(ui.bold(line))
        else:
            print(line)
    print()


def _print_drafting_models(models: list) -> None:
    """What drafted this writeup. One name is the ordinary case; two or
    more is the voice seam §8 warns about, and it stays visible on every
    resume and at completion rather than only in the scrollback of the
    beat where it happened."""
    if not models:
        return
    if len(models) == 1:
        print(ui.dim(f"Drafted by {models[0]}."))
        return
    print(ui.yellow("Drafted by MORE THAN ONE model — the voice has a seam: "
                    + ", ".join(models) + "."))


def _print_model_change(info: dict) -> None:
    """One model drafts one writeup (design §8). It warns; it never
    blocks — the author may have a reason (an outage, a deliberate
    experiment), and an unblockable truth gets said loudly rather than
    enforced quietly."""
    if not info.get("model_changed_from"):
        return
    done = info.get("beats_drafted") or 0
    print(ui.yellow(
        f"!! DRAFTING MODEL CHANGED — {done} beat(s) of this writeup were "
        f"drafted by\n"
        f"!!   {info['model_changed_from']}, and this beat will be drafted "
        f"by\n"
        f"!!   {info['model']}. Two costs: the prompt cache is model-scoped, "
        f"so the\n"
        f"!!   stable layers are re-billed at write price from here on; and "
        f"the essay's\n"
        f"!!   voice will have a seam at beat n={info['beat']['n']}. Finish "
        f"the writeup on one\n"
        f"!!   model, or accept the seam deliberately."))


def _print_draft_usage(usage: dict) -> None:
    if usage.get("line"):
        print(ui.dim(usage["line"]))
    if usage.get("cache_cold"):
        print(ui.yellow(
            "!! cache: 0 tokens read on this beat, on a model that supports "
            "prompt\n"
            "!! caching. The stable layers (STYLE LAW, DRAFTING CONTEXT, "
            "PLAN, CONCEPTS)\n"
            "!! are being re-billed every beat — something in them changed "
            "since the last\n"
            "!! draft. Compare 'write draft --dry-run' block hashes across "
            "two beats to find it."))


def _write_draft(db, manuscript, config, prefix, dry_run: bool,
                 out: str | None = None) -> None:
    """`write draft` — the beat-drafting verb's whole surface."""
    from .llm import DraftError

    def announce(info: dict) -> None:
        _print_beat_spec(info["beat"])
        print(ui.dim(f"Drafting beat n={info['beat']['n']} on "
                     f"{info['model']} — this can take a minute…"))
        _print_model_change(info)

    try:
        result = api.write_draft(db, manuscript, config, prefix=prefix,
                                 dry_run=dry_run, on_start=announce)
    except DraftError as err:
        # Nothing was registered: write_propose is the last statement of
        # the success path, and every failure raises before it.
        sys.exit(f"{err}")
    if dry_run:
        payload = result["payload"]
        _print_beat_spec(result["beat"])
        target = result["model"] or (
            "no [writing] model configured — hand this payload to a "
            "drafter subagent with an empty context, then 'write critique' "
            "and 'write propose --critique …'")
        print(ui.dim(f"Payload for {target} — no call made."))
        # Provenance, on the dry run too: the conversational drafting flow
        # drafts under this prompt's rules, so it has to be named where the
        # payload is printed and not only after a billed call.
        print(ui.dim(f"Prompt: {result['prompt_location']}"))
        if out:
            # The clean-context road: the payload goes to a file that a
            # drafter with an empty context reads whole. The terminal gets
            # the hashes only, so nothing of the payload lands in the
            # orchestrating conversation.
            body = "\n\n".join(f"───── block {name}\n{text}"
                                for name, text in payload.blocks)
            Path(out).write_text(body + "\n", encoding="utf-8")
            for name, text in payload.blocks:
                print(ui.dim(f"block {name} — {len(text):,} chars — "
                             f"sha256 {payload.hashes[name][:12]}"))
            print(f"Payload written to {out} ({sum(payload.sizes.values()):,} "
                  f"chars). Assembly recorded for beat n={result['beat']['n']}.")
            return
        for name, text in payload.blocks:
            print()
            print(ui.bold(f"───── block {name} — {len(text):,} chars — "
                          f"sha256 {payload.hashes[name]}"))
            print(text)
        print()
        print(ui.dim("Identical stored state gives byte-identical blocks S "
                     "and A. A hash that moved between two beats IS the "
                     "cache invalidator."))
        return
    if result["blocked"]:
        print(ui.yellow(f"BLOCKED — {result['reason']}"))
        if result["question"]:
            print(ui.yellow(f"QUESTION — {result['question']}"))
        _print_draft_usage(result["usage"])
        sys.exit("nothing was registered and the cursor did not move — put "
                 "the question to the author. The answer usually becomes "
                 "'write plan --replace' on this beat.")
    print()
    print(ui.bold("WHY"))
    print(result["why"])
    print()
    print(ui.bold("SELF-CHECK"))
    print(result["self_check"])
    print()
    print(ui.bold("DRAFT"))
    print(result["draft"])
    print()
    print(ui.dim(f"Prompt: {result['prompt_location']}"))
    _print_draft_usage(result["usage"])
    print(f"Draft registered [{result['guidance_id'][:11]}] — "
          "author verdict: accept / accept with reworded stdin / "
          "reject --reason.")


def cmd_write(args):
    db = _open_db(args)
    manuscript = _manuscript(db, args)
    config = _load_config(args)
    prefix = getattr(args, "writeup", None)
    try:
        if args.action == "start":
            if not args.params:
                sys.exit("usage: write start <file> [--intent <id>]")
            road = _through_workflow(db, manuscript, args.params[0], "beats",
                                     reason=args.skip_reason, new=args.new)
            result = api.write_start(db, manuscript, config,
                                     args.params[0], args.intent,
                                     after=args.after, brief=_stdin_text(),
                                     new=args.new, style=args.style)
            _record_road(db, manuscript, road)
            w = result["writeup"]
            print(f"Writeup [{w['id'][:11]}] on {w['file']}.")
            if result["created"]:
                print(f"Created {w['file']} (empty); style guide "
                      f"'{result['style']}' attached.")
                print(f"Pinned v{result['source_version_no']} as the "
                      f"pre-writeup state ({result['source_chars']} chars) — "
                      f"abandon deletes {w['file']}.")
            else:
                print(f"Pinned v{result['source_version_no']} as raw material "
                      f"({result['source_chars']} chars); file truncated.")
            print()
            _print_intent_set(
                result,
                "Intents named" if result["intents"].get("manual")
                else "Intents in scope")
            if result["intents"].get("manual"):
                if result["outside_scope"]:
                    print(ui.dim(
                        "  note: an intent above is scoped outside this "
                        "essay — you reached for it explicitly, which is "
                        "yours to do."))
                print(ui.dim("  Derivation was skipped: --intent names the "
                             "set. The first flag is the primary."))
            else:
                print(ui.dim("  Adjust before the plan: write intents "
                             "--add <id> | --remove <id> | --primary <id>"))
            if result["many_manuscript_wide"]:
                print(ui.yellow(
                    f"  ⚠ {result['manuscript_wide']} book-wide intents are "
                    f"in scope and will attach to EVERY writeup. They are "
                    f"unscoped, not book-wide by decision. Run the scope "
                    f"triage — ask the assistant, or: "
                    f"authorlm intent scope --triage"))
            if result["chapter_undecidable"]:
                print(ui.dim(
                    "  note: this file has no toc entry yet, so no "
                    "chapter-scoped intent can be derived for it. Its entry "
                    "lands at 'write complete'; until then name any by hand "
                    "with --intent."))
            for row in result["proposed_in_scope"]:
                print(ui.dim(
                    f"  note: proposed (untriaged) intent [{row['id'][:8]}] "
                    f"also covers this essay — 'critique triage' settles it. "
                    f"It has NOT joined."))
            print()
            _print_brief(result["brief"])
            _print_drafting_context(result["drafting_context"])
            if not result["created"] and result["source_chars"]:
                print("Raw material: write digest prints the pinned original.")
            print("Next: ratify the beat plan — write plan (JSON on stdin).")
        elif args.action == "plan":
            raw = _stdin_text()
            if raw is None:
                sys.exit("write plan expects a JSON array of beat specs on "
                         "stdin (view the plan with write status)")
            try:
                beats = json.loads(raw)
            except json.JSONDecodeError as err:
                sys.exit(f"invalid plan JSON: {err}")
            result = api.write_plan(db, manuscript, beats, prefix=prefix,
                                    replace=args.replace)
            kept = f"kept {result['kept']} written, " if result["kept"] else ""
            print(f"Plan ratified: {kept}{result['added']} beat(s) ahead.")
            _print_intent_set(result, "Intents")
            for beat in result["plan"][result["cursor"]:]:
                _print_beat_spec(beat, label="  •")
        elif args.action == "intents":
            result = api.write_intents(
                db, manuscript, add=args.add or (),
                remove=args.remove_intent or (), primary=args.primary,
                defer=args.defer, ignore=args.ignore or (),
                reason=args.reason, prefix=prefix)
            for change in result["changed"]:
                print(f"Intent set: {change}.")
            _print_intent_set(result, "Intents")
            if result.get("rebills_prefix"):
                print(ui.yellow(
                    "  Block A changed, so the next beat re-bills the cached "
                    "prefix once. A join is cheapest at a replan, which "
                    "invalidates block A anyway."))
        elif args.action == "status":
            result = api.write_status(db, manuscript, prefix=prefix)
            w = result["writeup"]
            plan = result["plan"]
            print(f"Writeup [{w['id'][:11]}] on {w['file']} ({w['status']}) — "
                  f"beat {min(w['cursor'] + 1, len(plan))}/{len(plan)}."
                  if plan else
                  f"Writeup [{w['id'][:11]}] on {w['file']} ({w['status']}) — no plan yet.")
            _print_intent_set(result, "Intents")
            _print_newly_in_scope(result)
            if result["current_beat"]:
                _print_beat_spec(result["current_beat"], label="Current")
            if result["pending_proposal"]:
                print(f"Pending proposal [{result['pending_proposal']['id'][:11]}] "
                      "awaits a verdict (accept / reject --reason).")
            if result["tallies"]:
                print("Verdicts: " + ", ".join(
                    f"{k} {v}" for k, v in sorted(result["tallies"].items())))
            for lesson in result["learnings"]:
                print(ui.dim(f"  learning: {lesson}"))
            _print_drafting_models(result["drafting_models"])
            _print_brief(result["brief"])
            if result["digest"]:
                print()
                print(f"Digest: {_digest_counts(result['digest'])}.")
            _print_accounting(result["accounting"])
            _print_marker_warning(result, w["file"])
            _print_drafting_context(result["drafting_context"])
        elif args.action == "digest":
            raw = _stdin_text()
            if args.dispositions and args.show:
                sys.exit("write digest: --dispositions and --show are "
                         "different verbs — pick one")
            payload = dispositions = None
            if args.show:
                if raw is not None:
                    sys.exit("write digest --show takes no stdin — it prints "
                             "what is already stored")
            elif raw is not None:
                try:
                    parsed = json.loads(raw)
                except json.JSONDecodeError as err:
                    sys.exit(f"invalid digest JSON: {err}")
                if args.dispositions:
                    dispositions = parsed
                else:
                    payload = parsed
            elif args.dispositions:
                sys.exit("write digest --dispositions expects a JSON object "
                         'of {"<point id>": {"disposition": …}} on stdin')
            result = api.write_digest(db, manuscript, payload=payload,
                                      dispositions=dispositions,
                                      prefix=prefix, replace=args.replace,
                                      show=args.show)
            if result["mode"] == "source":
                print(ui.bold(f"PINNED SOURCE — {result['file']} "
                              f"(v{result['source_version_no']}, "
                              f"{result['source_chars']} chars)"))
                print()
                print(result["source_text"])
                print()
                print("Next: extract the digest and have the author review "
                      "it, then: write digest (JSON on stdin).")
            elif result["mode"] == "recorded":
                digest = result["digest"]
                verb = "replaced" if result["replaced"] else "recorded"
                print(f"Digest {verb}: {_digest_counts(digest)}.")
                for item in digest["inconsistencies"]:
                    against = (f"vs {item['with']}" if item.get("with")
                               else "internal")
                    print(ui.yellow(f"  {item['id']} · {against} — "
                                    f"{item['note']}"))
                accounted = (result["accounting"]["point_count"]
                             - len(result["accounting"]["unaccounted"]))
                print(f"Accounting: {accounted}/"
                      f"{result['accounting']['point_count']} points "
                      f"dispositioned.")
            elif result["mode"] == "dispositions":
                overwritten = (f"; {len(result['overwritten'])} overwritten"
                               if result["overwritten"] else "")
                print(f"Dispositions recorded: {result['recorded']} "
                      f"({result['kept']} kept, {result['removed']} "
                      f"removed){overwritten}.")
                for change in result["overwritten"]:
                    print(ui.dim(f"  {change} (overwritten)"))
                _print_accounting(result["accounting"])
            else:
                if not result["digest"]:
                    print("No digest recorded for this writeup yet — "
                          "write digest (JSON on stdin).")
                else:
                    print(json.dumps(result["digest"], indent=2))
                _print_accounting(result["accounting"])
        elif args.action == "draft":
            _write_draft(db, manuscript, config, prefix,
                         dry_run=getattr(args, "dry_run", False),
                         out=getattr(args, "out", None))
        elif args.action == "show":
            from . import lint as lint_mod

            result = api.write_show(db, manuscript, prefix=prefix)
            marked = result["marked"]
            omitted = 0
            if getattr(args, "changed", False):
                kept, omitted = lint_mod.changed_only(marked)
                marked = "\n\n".join(kept)
            if getattr(args, "html", False):
                if getattr(args, "changed", False) and not kept:
                    print('<p class="chg">No change against the original in '
                          'this beat.</p>')
                else:
                    print(lint_mod.marked_html(marked))
                    if omitted:
                        print(f'<p class="note">{omitted} unchanged '
                              f'paragraph(s) not shown.</p>')
                return
            _print_beat_spec(result["beat"])
            if getattr(args, "plain", False):
                print(result["draft"])
            elif getattr(args, "changed", False) and not kept:
                print("**No change against the original in this beat.**")
            else:
                print(marked)
                if omitted:
                    print(f"({omitted} unchanged paragraph(s) not shown.)")
            if not getattr(args, "plain", False):
                print()
                print(ui.dim(
                    "Bold = changed against the pinned original; a "
                    "paragraph bold whole is new material. The essay's own "
                    "bolding is not shown in this view."
                    if result["rewrite"] else
                    "Not a rewrite: the whole beat is new material."))
        elif args.action == "landed":
            result = api.write_landed(db, manuscript, prefix=prefix)
            t = result["totals"]
            print(ui.bold(f"{result['file']}: {t['exact']} paragraph(s) landed "
                          f"exactly, {t['changed']} reworded, "
                          f"{t['missing']} MISSING."))
            for beat in result["beats"]:
                flag = ui.yellow if beat["missing"] else ui.dim
                print(flag(f"  beat n={beat['n']}: {beat['exact']} exact, "
                           f"{beat['changed']} reworded, "
                           f"{beat['missing']} missing"))
                for para in beat["paragraphs"]:
                    if para["verdict"] == "missing":
                        print(ui.yellow(f"    MISSING: «{para['head']}…»"))
            if result["extra"]:
                print(ui.dim(f"  {len(result['extra'])} paragraph(s) in the "
                             f"file match no accepted beat — the author's "
                             f"own additions:"))
                for para in result["extra"][:12]:
                    print(ui.dim(f"    + «{para['head']}…»"))
        elif args.action == "critique":
            from . import lint as lint_mod

            text = _stdin_text()
            if not text:
                sys.exit("write critique expects the draft on stdin")
            result = api.write_critique(db, manuscript, text, prefix=prefix)
            report = result["lint"]
            if args.out:
                Path(args.out).write_text(result["payload"] + "\n",
                                          encoding="utf-8")
                print(f"Critic payload written to {args.out} "
                      f"({len(result['payload']):,} chars) for beat "
                      f"n={result['beat']['n']}.")
                print(ui.dim(f"Prompt: {result['prompt_location']}"))
            else:
                print(result["payload"])
            summary = lint_mod.render(report, "LINT (deterministic)")
            if report.errors:
                print(ui.yellow(summary))
                print(ui.yellow(
                    f"{len(report.errors)} lint ERROR(s): write propose will "
                    f"refuse this draft as it stands. Redraft, or "
                    f"--lint-override \"<why>\"."))
            elif report.warnings:
                print(ui.dim(summary))
            else:
                print(ui.dim("Lint: clean."))
        elif args.action == "propose":
            text = _stdin_text()
            critique = None
            if args.critique:
                critique = Path(args.critique).read_text(encoding="utf-8")
            result = api.write_propose(
                db, manuscript, text or "", args.why or "", prefix=prefix,
                critique=critique, no_critic=args.no_critic,
                lint_override=args.lint_override)
            _print_beat_spec(result["beat"])
            gates = result.get("gates") or {}
            if gates:
                print(ui.dim("Gates: assembly fresh; lint "
                             + (", ".join(gates.get("lint") or []) or "clean")
                             + (f" (override: {gates['lint_override']})"
                                if gates.get("lint_override") else "")
                             + f"; critic {gates.get('critic')}."))
            print(f"Draft registered [{result['guidance_id'][:11]}] — "
                  "author verdict: accept / accept with reworded stdin / "
                  "reject --reason.")
        elif args.action == "accept":
            llm = LLMClient(config)
            result = api.write_accept(db, manuscript, config,
                                      text=_stdin_text(), reason=args.reason,
                                      prefix=prefix, llm=llm)
            print(f"Beat n={result['beat']['n']} {result['decision']}.")
            _print_beat_collect(result["collect"])
            if result["plan_complete"]:
                print(ui.green("Plan complete — write complete when done."))
            elif result["next_beat"]:
                _print_beat_spec(result["next_beat"], label="Next")
        elif args.action == "reject":
            llm = LLMClient(config)
            result = api.write_reject(db, manuscript, args.reason or "",
                                      prefix=prefix, llm=llm)
            print(f"Beat n={result['beat']['n']} rejected — reason recorded "
                  "verbatim. Redraft with the reason in context.")
            if result["review"].get("seeded_belief"):
                print(ui.dim("Seeded candidate belief: "
                             f"{result['review']['seeded_belief']['statement']}"))
        elif args.action == "learn":
            # stdin only, like propose/accept/plan: a positional lesson after
            # -m trips argparse's greedy-empty nargs='*' and dies unrecognized.
            lesson = _stdin_text()
            if lesson is None:
                sys.exit("write learn expects the lesson on stdin "
                         "(e.g. a heredoc)")
            result = api.write_learn(db, manuscript, lesson, prefix=prefix)
            print(f"Learning recorded ({len(result['learnings'])} this writeup).")
        elif args.action == "complete":
            result = api.write_complete(db, manuscript, config, prefix=prefix)
            unwritten = (f", {result['beats_unwritten']} unwritten"
                         if result["beats_unwritten"] else "")
            print(f"Writeup [{result['writeup_id'][:11]}] completed — "
                  f"{result['beats_done']} beat(s){unwritten}.")
            _print_marker_warning(result, result["summary_hint"])
            _print_intent_dispositions(result["intent_dispositions"])
            if result["tallies"]:
                print("Verdicts: " + ", ".join(
                    f"{k} {v}" for k, v in sorted(result["tallies"].items())))
            for lesson in result["learnings"]:
                print(ui.dim(f"  learning: {lesson}"))
            _print_drafting_models(result["drafting_models"])
            accounting = result["accounting"]
            if accounting:
                unaccounted = accounting["unaccounted"]
                headline = (f"Removal accounting: {len(accounting['kept'])} "
                            f"point(s) kept, {len(accounting['removed'])} "
                            f"removed, {len(unaccounted)} UNACCOUNTED.")
                print(ui.yellow(headline) if unaccounted else headline)
                if unaccounted:
                    print(ui.yellow(
                        "  UNACCOUNTED — no disposition recorded, and no "
                        "'What Was Removed and Why' entry can be trusted "
                        "while these are open:"))
                    for point_id in unaccounted:
                        claim = accounting["claims"].get(point_id, "")
                        print(ui.yellow(f'    {point_id}  "{claim}"'))
                    print(ui.yellow("  Record them: write digest "
                                    "--dispositions  (JSON on stdin)."))
            # `--after start` is a SENTINEL, not a file: "after start"
            # reads as a file named start, which is the one thing the
            # sentinel exists because there is no file for.
            from . import summaries as _sums

            at_start = result["toc_placement"] == _sums.PLACEMENT_START
            where = ("at the start" if at_start
                     else f"after {result['toc_placement']}")
            if result["toc_registered"]:
                print(f"Registered {result['summary_hint']} in toc.toml "
                      f"{where}.")
            elif result["toc_registered"] is False:
                print(ui.yellow(
                    f"could not place {result['summary_hint']} in toc.toml "
                    f"automatically — add this stanza "
                    + ("at the top, before the first [[chapter]]:" if at_start
                       else f"after the {result['toc_placement']} entry:")))
                print(result["toc_stanza"])
            print(ui.dim(
                f"{result['summary_hint']}'s summary is now stale — run "
                f"'summarize rebuild' before the next writeup or critique "
                f"pass on its neighbours."))
            print("Intent completion is separate: intent complete "
                  f"{result['intent_id'][:11]} (runs episode analysis).")
        elif args.action == "abandon":
            result = api.write_abandon(db, manuscript, config, prefix=prefix)
            if result["deleted"]:
                print(f"Writeup [{result['writeup_id'][:11]}] abandoned; "
                      f"{result['file']} deleted — the writeup created it, "
                      f"so the restore target is nonexistence.")
                if result["had_text"] and result["preserved_in_version"]:
                    print(f"Its text is preserved in "
                          f"v{result['preserved_in_version']} (nothing typed "
                          f"into it was lost).")
            else:
                restored = ("file restored from the pinned source version"
                            if result["restored"] else
                            ui.yellow("source version missing — file NOT restored"))
                print(f"Writeup [{result['writeup_id'][:11]}] abandoned; "
                      f"{restored}.")
    except (LookupError, ValueError) as err:
        sys.exit(str(err))


def cmd_profile(args):
    """Manuscript profiles: declared context (market, positioning, …) in
    _profiles/ — observation-invisible, synced with a separate workspace
    Doc. Consulted on demand; never drafting law."""
    from . import gdocs

    db = _open_db(args)
    manuscript = _manuscript(db, args)
    root = Path(manuscript["path"]) / "_profiles"
    key = getattr(args, "key", None)
    filename = (key if key and key.endswith(".md") else f"{key}.md") if key else None
    try:
        if args.action == "list":
            files = sorted(root.glob("*.md")) if root.exists() else []
            if not files:
                print("No profiles yet. Create one: profile set market "
                      "(content on stdin).")
                return
            for f in files:
                words = len(f.read_text(encoding="utf-8").split())
                print(f"  {f.stem} — {words:,} words")
        elif args.action == "show":
            if not filename:
                sys.exit("usage: profile show <key>")
            path = root / filename
            if not path.exists():
                sys.exit(f"no profile '{key}' — see 'profile list'")
            print(path.read_text(encoding="utf-8"))
        elif args.action == "set":
            if not filename:
                sys.exit("usage: profile set <key>  (content on stdin)")
            text = _stdin_text()
            if text is None:
                sys.exit("profile set expects the content on stdin")
            root.mkdir(parents=True, exist_ok=True)
            (root / filename).write_text(text.strip() + "\n", encoding="utf-8")
            print(f"Profile '{key}' stored "
                  f"({len(text.split()):,} words). Overwrites are whole — "
                  "profiles are declarations.")
        elif args.action in ("push", "pull"):
            config = _load_config(args)
            try:
                service = gdocs.get_service(config, args.workspace,
                                            interactive=False)
                docs_service = gdocs.get_docs_service(config, args.workspace,
                                                      interactive=False)
            except ValueError as err:
                sys.exit(f"error: {err}")
            bridge = gdocs.workspace_bridge(manuscript)
            if args.action == "push":
                targets = ([filename] if filename
                           else gdocs._reading_order_files(bridge))
                if not targets:
                    sys.exit("no profiles to push — 'profile set' first")
                for target in targets:
                    result = gdocs.push_doc(db, manuscript, target,
                                            service=service,
                                            docs_service=docs_service,
                                            bridge=bridge)
                    print(f"Pushed profile {result['relpath']} → tab "
                          f"{ui.dim(ui.link(result['url']))}")
                print(ui.yellow("Checked out to the workspace Doc — edit "
                                "there, then 'profile pull'."))
            else:
                # Snapshot before the pull can overwrite anything
                # (BUG-1 / A2): a base-less mapped file's pull is
                # destructive, and this is the recovery point.
                with contextlib.redirect_stdout(io.StringIO()):
                    api.collect(db, manuscript, config, source="pre-doc-pull")
                result = gdocs.pull_doc(db, manuscript, filename,
                                        service=service,
                                        docs_service=docs_service,
                                        bridge=bridge)
                for relpath in result.get("adopted", []):
                    print(ui.green(f"New profile imported from Doc tab: "
                                   f"{relpath}"))
                for relpath in result.get("readopted", []):
                    print(f"Relinked workspace tab for {relpath}.")
                for old, new in result.get("renamed", []):
                    print(ui.yellow(f"warning: the tab for {old} is now "
                                    f"titled '{new}' — rename it back."))
                for t in result.get("ambiguous_tabs", []):
                    print(ui.yellow(f"warning: duplicate/ambiguous tab "
                                    f"'{t}' left untouched."))
                if result.get("ignored_tabs"):
                    print(ui.dim("Ignoring non-profile tab(s): "
                                 + ", ".join(result["ignored_tabs"])))
                for relpath in result["changed"]:
                    print(f"Pulled profile {relpath} (normalized).")
                for relpath in result["conflicts"]:
                    print(ui.yellow(f"CONFLICT: {relpath} changed both "
                                    "locally and in its tab — untouched."))
                comments = result.get("comments") or []
                if comments:
                    print(ui.bold(f"Comments to address ({len(comments)}):"))
                    for c in comments:
                        print(f"  • [{c['location']}] on \"{c['quote']}\"")
                        print(f"    {c['content']}")
                    print(ui.dim("Ingested and left open in the Doc "
                                 "as margin threads."))
                if not result["changed"] and not result["conflicts"] \
                        and not comments and not result.get("adopted"):
                    print("Profiles identical to the workspace Doc — clean "
                          "round trip.")
                print(ui.dim("Checkouts cleared — local editing is safe "
                             "again."))
    except (LookupError, ValueError) as err:
        sys.exit(str(err))


def _extract_scope(db: Database, manuscript: dict, args, knob: dict
                   ) -> list[tuple[str, list[dict] | None]]:
    """(file, units) in reading order for `extract`: the named files
    (all their units, or `--section`'s), the whole book with `--full`, else
    the sections changed since the extraction watermark (everything when
    there is none). `units` None means every unit of the file."""
    from . import extraction as ex
    from .structure import find_file
    from .revisions import read_manuscript_files

    files = read_manuscript_files(Path(manuscript["path"]))
    if args.section and len(args.target or []) != 1:
        sys.exit("error: --section names a section of ONE file: "
                 "extract <file> --section <n|heading>")
    if args.target:
        try:
            return [(find_file(files, f), None) for f in args.target]
        except LookupError as err:
            sys.exit(f"error: {err}")
    if args.full:
        return [(name, None) for name in ex.eligible_files(files)]
    changed = ex.changed_units(db, manuscript, files,
                               int(knob["max_section_chars"]))
    if changed is None:
        return [(name, None) for name in ex.eligible_files(files)]
    return list(changed.items())


def _extract_payloads(db: Database, manuscript: dict, args, knob: dict
                      ) -> list[tuple[str, list]]:
    from . import extraction as ex
    from .revisions import read_manuscript_files

    out = []
    for name, units in _extract_scope(db, manuscript, args, knob):
        if ex.is_in_flight(read_manuscript_files(
                Path(manuscript["path"])).get(name, "")):
            # Named while held by an active writeup: nothing to mine, and
            # never a marker sent to a model. Dropped, said, the rest runs.
            print(ui.dim(f"{name}: held by an active writeup (its text on "
                         "disk is the placeholder) — skipped."))
            continue
        try:
            payloads = ex.assemble_essay(db, manuscript, name, args.section,
                                         units=units, knob=knob)
        except (LookupError, ValueError) as err:
            sys.exit(f"error: {err}")
        if payloads:
            out.append((name, payloads))
    return out


def _ask_adjudicator(intro: str):
    """The run-time question of ruling §0.2, on the terminal: the offered
    models with their estimated cost; a number, Enter for the default, or
    q to stop before anything is spent."""
    def ask(rows: list[dict]) -> str | None:
        print(intro)
        default = next((i for i, r in enumerate(rows, 1) if r["default"]), 1)
        while True:
            answer = input(f"Adjudicator [1-{len(rows)}, Enter = {default}, "
                           "q = stop]: ").strip().lower()
            if answer in ("q", "quit", "stop"):
                return None
            if not answer:
                return rows[default - 1]["model"]
            if answer.isdigit() and 1 <= int(answer) <= len(rows):
                return rows[int(answer) - 1]["model"]
            print(f"  one of 1-{len(rows)}, Enter, or q")
    return ask


def _extract_choose(config: dict, knob: dict, essays: list, llm, args,
                    est: dict | None = None) -> str | None:
    """Price the scope and settle the adjudicator before the first call.
    `est` is given by the replay, which knows its candidate count."""
    from . import extraction_adjudicator as adj

    if est is None:
        est = adj.estimate_scope(essays, knob["proposable_relations"])
    rows = None
    if not args.adjudicator and knob.get("adjudicator_prompt") != "default":
        rows = adj.choice_rows(config, knob, est)
    model = llm.model if llm is not None else None
    intro = adj.render_choices(
        rows, est, model,
        adj.cost(model, est["extraction_in"], est["extraction_out"])
        if model else None) if rows else ""
    try:
        return adj.choose(config, knob, est, answer=args.adjudicator,
                          ask=_ask_adjudicator(intro)
                          if sys.stdin.isatty() else None)
    except LookupError as err:
        sys.exit(f"error: {err}")


def _extract_screened(db: Database, manuscript: dict, args) -> None:
    from . import extraction as ex
    from .structure import find_file
    from .revisions import read_manuscript_files

    if len(args.target) != 2:
        sys.exit("usage: authorlm extract screened <file>")
    files = read_manuscript_files(Path(manuscript["path"]))
    try:
        rel = find_file(files, args.target[1])
    except LookupError as err:
        sys.exit(f"error: {err}")
    rows = ex.screened(db, manuscript, rel)
    if not rows:
        print(f"Nothing screened for {rel} — every candidate that passed the "
              "adjudicator reached triage.")
        return
    run = None
    for row in rows:
        if row["run"] != run:
            run = row["run"]
            print(ui.bold(f"run {run}"))
        print(f"  {row['score']:.2f}  {row['label']}  [§{row['unit']}]")
        print(ui.dim(f"        “{row['span']}” — {row['reason']}"))


def _extract_calibrate(db: Database, manuscript: dict, args,
                       config: dict) -> None:
    """`extract calibrate [--replay [file…]] [--gates-only]`
    (docs/extraction-redesign.md §4.6, §6.1). Not behind the
    [extraction] switch: calibration is what earns the switch (§5.5)."""
    from . import extraction as ex
    from . import extraction_adjudicator as adj
    from . import extraction_calibration as cal
    from .structure import find_file
    from .revisions import read_manuscript_files

    try:
        knob = ex.knobs(config, db, manuscript)
    except ValueError as err:
        sys.exit(f"error: {err}")
    if args.replay is None:
        print(cal.describe_current(db, manuscript, knob))
        return
    only = None
    named = [*args.target[1:], *args.replay]
    if named:
        files = read_manuscript_files(Path(manuscript["path"]))
        try:
            only = [find_file(files, f) for f in named]
        except LookupError as err:
            sys.exit(f"error: {err}")
    replay = cal.prepare(db, manuscript, knob, only=only)
    if not replay.groups:
        print("No historical candidates to replay.")
        return
    judge = None
    if not args.gates_only:
        model = _extract_choose(config, knob, [], None, args,
                                est=cal.estimate(replay))
        if model is None:
            print("Stopped before any call; nothing was spent.")
            return
        judge = adj.adjudicator_llm(config, model)
        if not judge.enabled:
            sys.exit("error: the replay's adjudicator needs an LLM — [llm] "
                     "enabled = true, and the model's key in .env (or "
                     "--gates-only, which needs none).")
        cal.adjudicate(replay, judge)
    section = (config.get("extraction") or {})
    configured = {k: section.get(k, ex.KNOB_DEFAULTS[k])
                  for k in ("max_concepts_per_essay", "max_links_per_essay")}
    report = cal.measure(replay, knob, configured)
    print(cal.render(report))
    if report["adjudicated"]:
        entry = cal.record(db, manuscript, report, ex.new_run_id("calibrate"),
                           ex.spent(judge))
        print(f"Recorded as {entry['id']}: the next run reads these "
              "thresholds.")
        _report_llm(judge)


def _extract_backup(db: Database) -> None:
    """`extract backup` (docs/extraction-redesign.md §5.1): the WAL-safe
    copy the migration is rolled back to."""
    from . import extraction_migration as mig

    path = mig.backup(db)
    print(f"Backup written: {path}")


def _extract_migrate(db: Database, manuscript: dict, args,
                     config: dict) -> None:
    """`extract migrate [--dry-run] [--gates-only] [--adjudicator M]
    [--run ID] [--undo ID]` (docs/extraction-redesign.md §5.2-5.3, §5.6).
    Not behind the [extraction] switch: the migration is what prepares
    the graph for it."""
    from . import extraction as ex
    from . import extraction_adjudicator as adj
    from . import extraction_migration as mig

    run_id = args.run or mig.DEFAULT_RUN
    if args.undo:
        report = mig.undo(db, manuscript, args.undo)
        print(mig.render_undo(report))
        return
    try:
        knob = ex.knobs(config, db, manuscript)
    except ValueError as err:
        sys.exit(f"error: {err}")
    prior = [r for r in ex.runs(db, manuscript)
             if r.get("kind") == "migrate" and r.get("id") == run_id]
    if prior and not args.dry_run:
        sys.exit(f"error: migration run '{run_id}' is already recorded on "
                 f"this manuscript — undo it first (extract migrate --undo "
                 f"{run_id}) or name another with --run.")
    judge = None
    if not args.gates_only:
        gated = mig.plan(db, manuscript, knob, run_id=run_id)
        model = _extract_choose(config, knob, [], None, args,
                                est=mig.estimate(gated, knob))
        if model is None:
            print("Stopped before any call; nothing was spent.")
            return
        judge = adj.adjudicator_llm(config, model)
        if not judge.enabled:
            sys.exit("error: the migration's adjudicator needs an LLM — "
                     "[llm] enabled = true, and the model's key in .env (or "
                     "--gates-only, which needs none).")
    p = mig.plan(db, manuscript, knob, judge_llm=judge, run_id=run_id)
    text = mig.render_plan(p)
    if args.dry_run:
        out = db.path.parent / f"extraction-migration-{run_id}-dry-run.txt"
        out.write_text(text + "\n", encoding="utf-8")
        print(text)
        print(f"\nDry run: nothing written to the database. Report: {out}")
        if judge is not None:
            _report_llm(judge)
        return
    report = mig.apply(db, manuscript, p)
    print(text)
    print()
    print(mig.render_report(report))
    if judge is not None:
        _report_llm(judge)


def _extract_runs(db: Database, manuscript: dict) -> None:
    from . import extraction as ex

    entries = ex.runs(db, manuscript)
    if not entries:
        print("No extraction runs recorded for this manuscript.")
        return
    for e in entries:
        money = f"${e['cost']:.2f}" if e.get("cost") is not None else "cost ?"
        if e.get("kind") in ("migrate", "migrate-undo"):
            print(f"{e['started'][:16]}  {e['id']}  {e['kind']}  "
                  f"{e.get('adjudicator') or 'gates only'}  "
                  f"{json.dumps(e.get('report'))}"
                  + ("  INCOMPLETE" if e.get("incomplete") else ""))
        elif e.get("kind") == "calibrate":
            print(f"{e['started'][:16]}  {e['id']}  calibrate  "
                  f"{e.get('model')}  {e.get('units')} essay(s)  {money}  "
                  f"thresholds: {json.dumps(e.get('thresholds'))}")
        else:
            reached = e.get("reached") or {}
            print(f"{e['started'][:16]}  {e['id']}  extract  {e.get('model')}"
                  f" → {e.get('adjudicator')}  {e.get('units')} section(s)  "
                  f"{money}  reached {reached.get('concepts', 0)}c/"
                  f"{reached.get('relations', 0)}r/"
                  f"{reached.get('proposals', 0)}p"
                  + ("  INCOMPLETE" if e.get("incomplete") else ""))


def cmd_extract(args):
    """The redesigned extraction (docs/extraction-redesign.md §4.9). No
    flag: print the assembled payloads, no model call, nothing written
    (the polarity of `filter run`). `--native`: make the calls. The first
    word may instead be `screened <file>` or `runs`."""
    from . import extraction as ex

    db = _open_db(args)
    manuscript = _manuscript(db, args)
    action = args.target[0] if args.target and args.target[0] in (
        "screened", "runs", "calibrate", "backup", "migrate") else None
    if action == "calibrate":
        _extract_calibrate(db, manuscript, args, _load_config(args))
        return
    if action == "backup":
        _extract_backup(db)
        return
    if action == "migrate":
        _extract_migrate(db, manuscript, args, _load_config(args))
        return
    if action == "screened":
        _extract_screened(db, manuscript, args)
        return
    if action == "runs":
        _extract_runs(db, manuscript)
        return
    config = _load_config(args)
    try:
        knob = ex.knobs(config, db, manuscript)
    except ValueError as err:
        sys.exit(f"error: {err}")
    if not args.native:
        essays = _extract_payloads(db, manuscript, args, knob)
        if not essays:
            print("Nothing to extract — no section changed since the last "
                  "extraction. Name a file, or use --full.")
            return
        for _name, payloads in essays:
            print(ex.render_essay(payloads))
        return
    if not ex.extraction_enabled(config):
        sys.exit("error: " + ex.DISABLED_MESSAGE)
    if not ex.manuscript_extraction_enabled(db, manuscript):
        sys.exit("error: " + ex.MANUSCRIPT_DISABLED_MESSAGE)
    llm = ex.extraction_llm(config, knob)
    if not llm.enabled:
        sys.exit("error: extraction needs an LLM — [llm] enabled = true in "
                 "config.toml, and the model's key in .env.")
    version = collect_revision(db, manuscript, session_id=None,
                               source="extract")
    if version:
        print(f"Collected revision v{version['version_no']}.")
    essays = _extract_payloads(db, manuscript, args, knob)
    if not essays:
        print("Nothing to extract — no section changed since the last "
              "extraction. Name a file, or use --full.")
        return
    model = _extract_choose(config, knob, essays, llm, args)
    if model is None:
        print("Stopped before any call; nothing was spent.")
        return
    from . import extraction_adjudicator as adj

    judge = adj.adjudicator_llm(config, model)
    report = ex.run(db, manuscript, essays, extract_llm=llm, judge_llm=judge,
                    knob=knob, run_id=ex.new_run_id("extract"),
                    advance_watermark=not args.target)
    print(ex.render_run(report))
    _report_llm(llm)
    _report_llm(judge)


def cmd_guide(args):
    db = _open_db(args)
    manuscript = _manuscript(db, args)
    session = _require_session(db, manuscript)
    llm = LLMClient(_load_config(args))
    rows = generate_guidance(db, manuscript, session, llm=llm)
    for note in intent_coverage_notes(db, manuscript):
        print(ui.yellow("note: ") + note + "\n")
    if rows[0]["kind"] == "abstention":
        print("AuthorLM abstains — no editorially justified suggestion.")
        print(f"Why: {rows[0]['explanation']}")
        _report_llm(llm)
        return
    print(f"{len(rows)} suggestion(s):\n")
    structural_marked = False
    for row in rows:
        if not structural_marked and row["kind"] not in INTENT_KINDS and any(
            r["kind"] in INTENT_KINDS for r in rows
        ):
            print(ui.dim("— standing manuscript findings (independent of your intent) —\n"))
            structural_marked = True
        print(f"{ui.bold('[' + str(row['batch_index']) + ']')} "
              f"({ui.cyan(row['kind'])}) {row['suggestion']}")
        print(ui.dim(f"    Why: {row['explanation']}") + "\n")
    print(ui.dim("Review each: review <n> accept | reject | modify | defer [--explain \"...\"]"))
    _report_llm(llm)


def cmd_review(args):
    from . import api

    db = _open_db(args)
    manuscript = _manuscript(db, args)
    session = _require_session(db, manuscript)
    decisions = [d for d in ("accept", "reject", "modify", "defer") if getattr(args, d)]
    if len(decisions) != 1:
        sys.exit("error: pass exactly one of --accept / --reject / --modify / --defer.")
    decision = {"accept": "accepted", "reject": "rejected",
                "modify": "modified", "defer": "deferred"}[decisions[0]]
    llm = LLMClient(_load_config(args))
    try:
        result = api.review(db, manuscript, session, args.index, decision,
                            args.explain, llm=llm)
    except (LookupError, ValueError) as err:
        sys.exit(f"error: {err}.")
    print(f"Recorded: [{args.index}] {decision}.")
    for belief in result["beliefs"]:
        print(
            f"Belief \"{belief['statement']}\" → confidence {belief['confidence']} "
            f"[{belief['status']}] ({belief['supporting']}+ / {belief['contradicting']}-)"
        )
    if result["seeded_belief"]:
        seeded = result["seeded_belief"]
        if seeded.get("kind") == "revival_proposal":
            print(
                f"Your explanation supports the retired belief "
                f"\"{seeded['statement']}\" — a revival proposal was filed "
                f"(see 'proposal list')."
            )
        else:
            print(
                f"Your explanation seeded a candidate belief: \"{seeded['statement']}\" "
                f"(confidence {seeded['confidence']})"
            )
    if args.explain and not result["seeded_belief"]:
        print("Explanation recorded as high-weight evidence.")
    _report_llm(llm)


def cmd_belief(args):
    db = _open_db(args)
    manuscript = _manuscript(db, args)
    if args.action == "show":
        if not args.id:
            sys.exit("usage: authorlm belief show <id-prefix>")
        rows = [dict(r) for r in db.all(
            "SELECT * FROM editorial_beliefs WHERE manuscript_id = ?",
            (manuscript["id"],)) if r["id"].startswith(args.id)
            or args.id in r["id"]]
        if not rows:
            sys.exit(f"error: no belief matching '{args.id}'.")
        for row in rows:
            meta = loads(row.get("metadata"), {}) or {}
            bar = f"{row['supporting']}+ / {row['contradicting']}-"
            print(ui.bold(f"[{row['id']}] \"{row['statement']}\""))
            promotes = bel_mod.validate_min_support(row["source"])
            print(ui.dim(
                f"  {row['status']} · confidence {row['confidence']} · {bar}"
                f" · source {row['source']} · raised {row['created_at'][:19]}"))
            if row["status"] == "candidate":
                need = max(0, promotes - row["supporting"])
                print(ui.dim(f"  needs {need} more supporting observation(s) "
                             f"to act (bar for {row['source']}: {promotes})"))
            elif row["status"] == "validated":
                # Only sources a LoopSpec claims are consulted by the screen;
                # every other validated belief surfaces as guidance instead.
                from . import loop as _loop

                queues = [sp.key for sp in _loop.REGISTRY.values()
                          if sp.source == row["source"]]
                if queues:
                    print(ui.yellow(
                        "  ACTING: screens new proposals in "
                        + ", ".join(queues) + ". Not ratified by you — "
                        f"'belief convert {row['id'][:8]} --aspect <aspect>' "
                        "makes it law."))
                else:
                    print(ui.dim(
                        "  validated: surfaces as a reminder in guidance. It "
                        f"does not screen proposals — no queue reads "
                        f"'{row['source']}' beliefs."))
            if meta.get("scope_kind"):
                print(ui.dim(f"  scope: {meta['scope_kind']} "
                             f"{meta.get('scope_ref', '')}"))
            if meta.get("example"):
                print(f"  e.g. {meta['example'][:300]}")
            if meta.get("original_explanation"):
                print("  distilled from your words:")
                print(ui.dim(f"    “{meta['original_explanation'][:600]}”"))
            for number, question in enumerate(
                    loads(row["outstanding_questions"], []), start=1):
                print(ui.dim(f"  Q{number}: {question}"))
            ev = db.all(
                "SELECT * FROM evidence WHERE supports_belief = ? "
                "ORDER BY created_at DESC LIMIT 8", (row["id"],))
            if ev:
                print("  evidence on record:")
                for e in ev:
                    print(ui.dim(f"    [{e['signal']}] {e['target'][:110]}"))
            folded = db.one(
                "SELECT COUNT(*) AS n FROM knowledge_proposals "
                "WHERE manuscript_id = ? AND state = 'dismissed' "
                "AND json_extract(metadata, '$.law') = ?",
                (manuscript["id"], row["id"]))["n"]
            if folded:
                print(ui.yellow(f"  has folded {folded} proposal(s) — "
                                f"'proposal list --belief {row['id'][:8]}' "
                                "to check its work"))
        return

    if args.action == "list":
        rows = db.all(
            "SELECT * FROM editorial_beliefs WHERE manuscript_id = ? "
            "AND status != 'retired' ORDER BY confidence DESC",
            (manuscript["id"],),
        )
        if not rows:
            print("No editorial beliefs learned yet. They emerge from your reviews.")
        any_questions = False
        for row in rows:
            questions = loads(row["outstanding_questions"], [])
            print(
                f"[{row['id'][:8]}] ({row['status']}, confidence {row['confidence']}) "
                f"\"{ui.bold(row['statement'])}\" — {row['supporting']}+ / {row['contradicting']}-"
            )
            for number, question in enumerate(questions, start=1):
                any_questions = True
                print(ui.dim(f"    Q{number}: {question}"))
        if any_questions:
            print(ui.dim('  → answer: belief answer <id> "your answer" '
                         "[--index N]  (N = the Q number, default 1)"))
    elif args.action == "retire":
        try:
            result = api.retire_belief(db, manuscript, args.id, args.reason)
        except (LookupError, ValueError) as err:
            sys.exit(str(err))
        print(f"Belief retired: \"{result['statement']}\" "
              "(statement stays banned from re-seeding).")
    elif args.action == "demote":
        try:
            result = api.demote_belief(db, manuscript, args.id, args.reason)
        except (LookupError, ValueError) as err:
            sys.exit(str(err))
        print(f"Belief demoted to candidate: \"{result['statement']}\" "
              "(not retired — may re-validate on real evidence).")
    elif args.action == "merge":
        try:
            result = api.merge_beliefs(db, manuscript, args.id, args.answer,
                                        reason=args.reason)
        except (LookupError, ValueError) as err:
            sys.exit(str(err))
        print(f"Merged \"{result['merged']}\" into \"{result['statement']}\" "
              f"— now {result['supporting']}+ / {result['contradicting']}- "
              f"[{result['status']}, confidence {result['confidence']}].")
    elif args.action == "convert":
        try:
            result = api.convert_belief(
                db, manuscript, args.id, args.aspect,
                statement=args.statement, guide=args.guide, file=args.file,
                notes=args.notes, reason=args.reason)
        except (LookupError, ValueError) as err:
            sys.exit(str(err))
        print(f"Belief \"{result['statement']}\" converted to style element "
              f"[{result['style_element'][:8]}] (belief retired).")
    else:  # answer
        belief = _find_by_prefix(db, "editorial_beliefs", args.id, manuscript["id"])
        questions = loads(belief["outstanding_questions"], [])
        if not questions:
            sys.exit("error: that belief has no outstanding questions.")
        index = args.index - 1
        if not 0 <= index < len(questions):
            sys.exit(f"error: question index out of range (1..{len(questions)}).")
        answered = questions.pop(index)
        db.update(
            "editorial_beliefs", belief["id"],
            {"outstanding_questions": json.dumps(questions)},
        )
        ev = ko_fields("ev")
        ev.update(
            manuscript_id=manuscript["id"], episode_id=None,
            evidence_type="briefing_answer", signal="declared",
            target=f"Q: {answered} — A: {args.answer}",
            supports_belief=belief["id"], weight="high",
        )
        db.insert("evidence", ev)
        print("Answer recorded as declared evidence. Question closed.")


def _print_held(result: dict) -> None:
    """Name each paragraph a push held back because an open comment is
    anchored in it (it-e26a44f924be), with the comment, and the road."""
    held = result.get("held") or []
    if not held:
        return
    print(ui.yellow(f"Held {len(held)} paragraph(s) in {result['relpath']}: "
                    "an open comment is anchored in each; they push once "
                    "the comment is addressed."))
    for h in held:
        print(f"  ¶ {clamp(h['paragraph'], 70)}")
        for c in h["comments"]:
            print(f"    [{c['comment_id']}] «{clamp(c['quoted'], 50)}» "
                  f"{c['content']}")
    print(ui.dim("  A change request: doc propose <comment-id> (old/new "
                 "beside the comment). A question: answer in chat."))


def _doc_road_verb(db, manuscript: dict, args) -> None:
    """`doc diff | merge | resolve-comments` — the read-only three-way
    view, the three-way merge into a draft, and resolving addressed
    comments with a receipt."""
    from . import gdocs

    action = args.action
    ids = ([args.name] if args.name else []) + list(args.more or [])
    if action == "resolve-comments" and not ids:
        sys.exit("error: no comment ids given. authorlm doc "
                 "resolve-comments <comment-id>... ('doc pull' lists them)")
    if action in ("diff", "merge") and not args.name:
        sys.exit(f"error: no file named. authorlm doc {action} <file>")
    config = _load_config(args)
    try:
        service = gdocs.get_service(config, args.workspace,
                                    interactive=False)
        docs_service = (gdocs.get_docs_service(config, args.workspace,
                                               interactive=False)
                        if action != "resolve-comments" else None)
    except ValueError as err:
        sys.exit(f"error: {err}")
    if action == "resolve-comments":
        master = gdocs.doc_status(db, manuscript).get("_master_id")
        if not master:
            sys.exit("error: no master Google Doc yet. authorlm doc push")
        failed = [cid for cid in ids
                  if not gdocs.resolve_comments_with_receipt(
                      db, service, master, manuscript["id"], [cid])]
        print(f"Resolved {len(ids) - len(failed)} of {len(ids)} comment(s) "
              "with a receipt.")
        if failed:
            sys.exit(f"error: {len(failed)} comment(s) not resolved. "
                     f"authorlm doc resolve-comments {' '.join(failed)}")
        return
    try:
        if action == "diff":
            view = gdocs.doc_three_way(db, manuscript, args.name, service,
                                       docs_service)
        else:
            result = gdocs.doc_merge(db, manuscript, args.name, service,
                                     docs_service, out=args.out)
    except LookupError as err:
        sys.exit(f"error: {err}")
    if action == "merge":
        n = len(result["conflicts"])
        print(f"{result['relpath']}: state {result['state']}; merged "
              f"local/base/doc → {result['out']}")
        where = (": " + ", ".join(f"line {ln}" for ln in result["conflicts"])
                 if n else "")
        print(f"{n} conflict region(s){where}.")
        rel = result["relpath"]
        # The forced pull comes BEFORE the copy: it takes the Doc's text
        # as the new base, so the push that follows is not held back as
        # a conflict again (the old hint skipped it; 2026-11-12).
        print(ui.dim("next: settle each <<<<<<< local / ======= / >>>>>>> doc "
                     f"region in the draft, then 'doc pull {rel} --force' "
                     "(the Doc's text becomes the new base; your edits stay "
                     "in version history), copy the settled draft over the "
                     f"file, 'collect', and 'doc push {rel}'. Or settle it "
                     "on the Merge forms page, under Conflicts. Nothing was "
                     "pushed and the manuscript file is untouched."))
        return
    rel = view["relpath"]
    print(f"{rel}: state: {view['state']}")
    if view["base"] is None:
        print(ui.yellow(f"base: not found (pushed_hash "
                        f"{view['base_hash'] or 'none'} matches no saved "
                        "version); local→Doc instead:"))
        print(gdocs.unified(view["local"], view["doc"], "local", "doc")
              or "(no difference)")
        return
    print(f"base: pushed_hash {view['base_hash']}")
    print(ui.bold("base → Doc:"))
    print(gdocs.unified(view["base"], view["doc"], "base", "doc")
          or "(Doc unchanged since the push)")
    print(ui.bold("base → local:"))
    print(gdocs.unified(view["base"], view["local"], "base", "local")
          or "(local unchanged since the push)")
    if view["state"] == "conflict":
        print(ui.dim(f"next: 'doc merge {rel}' merges both sides against "
                     "the base into a draft."))


def _doc_read(db, manuscript: dict, args) -> None:
    """`doc read <file>`: one tab as it stands in the Doc, as JSON, for a
    tool that reaches AuthorLM through its command line
    (docs/outside-caller-design.md §3). It is `gdocs.read_manuscript`'s
    entry for the file, plus `versions`: the collected versions in which
    the file's text changed, oldest first. `--at N` prints the file's text
    at version N instead, with no Google call. Writes nothing."""
    import json as _json

    from . import docs as _docs
    from . import gdocs

    if not args.name:
        sys.exit("error: no file named. authorlm doc read <file>")
    try:
        rel = api._resolve_relpath(manuscript, args.name)
    except LookupError as err:
        sys.exit(f"error: {err}")
    if args.at is not None:
        version = _revisions.version_by_number(db, manuscript["id"], args.at)
        text = (_revisions._version_text(db, version["id"], rel)
                if version else None)
        if text is None:
            sys.exit(f"error: version {args.at} holds no {rel}. authorlm "
                     f"doc read {rel} lists the versions that do")
        print(_json.dumps({"file": rel, "version": args.at, "text": text},
                          ensure_ascii=False))
        return
    config = _load_config(args)
    try:
        report = gdocs.read_manuscript(
            db, manuscript,
            gdocs.get_service(config, args.workspace, interactive=False),
            gdocs.get_docs_service(config, args.workspace,
                                   interactive=False))
    except ValueError as err:
        sys.exit(f"error: {err}")
    versions, last = [], None
    # Each version under the name the file had then, so a rename loses no
    # version and another file's text under a reused name is not counted.
    held: dict[int, dict[str, str]] = {}
    for name in _docs.names_of(db, manuscript["id"], rel):
        for number, digest in _revisions.file_history(
                db, manuscript["id"], name):
            held.setdefault(number, {})[name] = digest
    for number in sorted(held):
        recorded = _revisions.version_by_number(
            db, manuscript["id"], number)["created_at"]
        digest = next((held[number][name] for name in _docs.names_at(
            db, manuscript["id"], rel, recorded) if name in held[number]),
            None)
        if digest not in (None, last):
            versions.append(number)
            last = digest
    print(_json.dumps({"file": rel, **report["files"][rel],
                       "comments_error": report["comments_error"],
                       "versions": versions}, ensure_ascii=False))


def _print_toc_pairs(pairs: dict, limit: int = 10) -> None:
    """The (file, parent) pairs one side has and the other lacks, at
    most `limit` per side."""
    if not pairs.get("doc") and not pairs.get("toc"):
        print("  Same parents on both sides; only the order differs.")
        return
    for side, label in (("doc", "Doc"), ("toc", "toc.toml")):
        rows = pairs.get(side) or []
        for name, parent in rows[:limit]:
            where = f"under {parent}" if parent else "(top level)"
            print(f"  {label}: {name} {where}")
        if len(rows) > limit:
            print(f"  {label}: … +{len(rows) - limit} more")


ASK_DEFAULTS = {"model": "openai/gpt-5.6-sol", "effort": "medium"}


def cmd_ask(args):
    """`authorlm ask`: one call to an outside model for a second opinion
    (author ruling 2026-11-09, "ask OpenAI what's best"). The caller
    composes the request: a system text with the constraints (style law,
    the voice, what must not change) and a user text with the passage and
    the question. One call, no retries, no tools; the reply is printed for
    the session to critique. Model and effort default to `[ask]` in
    config.toml, else OpenAI's Sol at medium reasoning."""
    from .llm import LLMClient

    config = _load_config(args)
    ask = config.get("ask", {}) or {}
    llm = LLMClient(config)
    llm.model = args.model or ask.get("model") or ASK_DEFAULTS["model"]
    llm.reasoning_effort = (args.effort or ask.get("effort")
                            or ASK_DEFAULTS["effort"])
    llm.purpose = "ask"
    system = (Path(args.system_file).read_text(encoding="utf-8")
              if args.system_file else (args.system or ""))
    user = (Path(args.file).read_text(encoding="utf-8") if args.file
            else sys.stdin.read())
    if not user.strip():
        sys.exit("error: nothing to ask: give --file or the request on stdin")
    reply = llm.complete(system, user)
    if reply is None:
        sys.exit(f"error: {llm.model} gave no reply (no key, or unreachable)")
    print(ui.dim(f"{llm.model} · effort {llm.reasoning_effort}"), file=sys.stderr)
    print(reply)
    if args.save:
        out = Path(args.save)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(f"# ask · {llm.model} · effort {llm.reasoning_effort}\n\n"
                       f"## System\n\n{system}\n\n## Request\n\n{user}\n\n"
                       f"## Reply\n\n{reply}\n", encoding="utf-8")


def _doc_share_access(args) -> None:
    """`doc access <file>` and `doc share <file> --commenter EMAIL`: a
    review copy's sharing, and sharing it with one reader
    (authorlm.doc_access). --json prints the report for other tools."""
    import json as _json

    from . import doc_access, gdocs

    if not args.name:
        sys.exit(f"usage: doc {args.action} <doc-id-or-url>"
                 + (" --commenter EMAIL" if args.action == "share" else ""))
    if args.action == "share" and not args.commenter:
        sys.exit("doc share needs --commenter EMAIL: the one reader to "
                 "give comment access")
    try:
        service = gdocs.get_service(_load_config(args), args.workspace,
                                    interactive=False)
        if args.action == "share":
            report = doc_access.share(service, args.name, args.commenter)
        else:
            report = doc_access.access(service, args.name,
                                       reader=args.commenter)
    except ValueError as err:
        sys.exit(f"error: {err}")
    if args.json:
        print(_json.dumps(report))
    else:
        print(f"{report['name']}  {report['url']}")
        for row in report["permissions"]:
            print(f"  {row['role']:<10} {row['type']:<7} {row['email']}")
        print("  download/print/copy: "
              + ("off for commenters and viewers"
                 if report["copy_requires_writer_permission"] else "ON"))
        if report.get("google_invited"):
            print("  no Google account on that address: Google emailed them "
                  "an invitation to the Doc")
        for problem in report["problems"]:
            print(ui.yellow(f"  problem: {problem}"))
        print("  confidential review copy: "
              + ("yes" if report["ok"] else "NO"))
    if not report["ok"]:
        raise SystemExit(1)


def cmd_doc(args):
    """The doc verbs; list, diff, push and pull end by naming the open
    workflows of the essays they touched (workflow/attention.py)."""
    try:
        _cmd_doc(args)
    finally:
        if getattr(args, "action", "") in ("list", "diff", "push", "pull"):
            _print_open_workflows(args, [args.name] if getattr(args, "name", None) else None)


def _print_open_workflows(args, names=None) -> None:
    """Name each open workflow instance (of the essays `names`, or all)
    and what has not landed; never stops the verb it follows."""
    try:
        from .workflow import attention

        db = _open_db(args)
        lines = attention.notes(db, _manuscript(db, args), names)
    except (Exception, SystemExit):  # a note must never fail the verb
        return
    if lines:
        print()
        print(ui.bold("Open workflows:"))
        for line in lines:
            print(f"  {line}")


def _cmd_doc(args):
    from . import docs

    db = _open_db(args)
    if args.action == "auth":
        # Workspace-level: one token serves every manuscript — no -m needed.
        from . import gdocs

        try:
            gdocs.get_service(_load_config(args), args.workspace, interactive=True)
        except ValueError as err:
            sys.exit(f"error: {err}")
        print("Google Drive authorization OK — token cached in "
              "~/.authorlm/gdocs_token.json.")
        return
    if args.action in ("share", "access"):
        _doc_share_access(args)
        return
    manuscript = _manuscript(db, args)
    if args.action == "bind":
        # Adopt an existing master Doc (fresh workspace, cloud session):
        # records its id so 'doc pull' fills the folder from its tabs.
        from . import gdocs

        if not args.name:
            sys.exit("usage: doc bind <doc-id-or-url> [-m <manuscript>] "
                     "[--force]")
        try:
            docs_service = gdocs.get_docs_service(
                _load_config(args), args.workspace, interactive=False)
            result = gdocs.bind_master(db, manuscript, args.name,
                                       docs_service, force=args.force)
        except (ValueError, LookupError) as err:
            sys.exit(f"error: {err}")
        except Exception as err:  # the Docs API: not found, no access
            sys.exit(f"error: cannot read that Doc: {err}")
        verb = "Rebound" if result["replaced"] else "Bound"
        print(f"{verb} {manuscript['name']} to {ui.link(result['url'])}")
        n = len(result["tabs"])
        print(f"  {n} .md tab(s) found; 'doc pull -m {manuscript['name']}' "
              "writes each as a local file.")
        if result["replaced"]:
            print(ui.dim(f"  previous Doc {result['replaced']} is no longer "
                         "linked; its per-file tab ids were dropped."))
        return
    if args.action == "threads":
        from . import threads as th

        board = th.ledger(db, manuscript["id"])
        if not board["counts"]:
            print("No margin threads yet. They begin when a Doc comment "
                  "gets a proposal: doc propose <comment-id>.")
            return
        print("Margin threads: " + ", ".join(
            f"{n} {state}" for state, n in sorted(board["counts"].items())))
        for row in board["open"]:
            print(f"  [{row['state']}] {row['file']}  "
                  f"«{(row['anchor_quote'] or '')[:50]}»  — {row['note']}")
        return
    if args.action == "propose":
        import json as _json

        from . import gdocs as gd

        if not args.name:
            sys.exit("usage: doc propose <comment-id> "
                     '(stdin: {"old": …, "new": …, "note": …})')
        payload = _stdin_text()
        if not payload:
            sys.exit("propose reads the proposal from stdin as JSON: "
                     '{"old": "exact current text", "new": "replacement", '
                     '"note": "one-line why"}')
        spec = _json.loads(payload)
        service = gd.get_service(_load_config(args), args.workspace)
        docs_service = gd.get_docs_service(_load_config(args), args.workspace)
        result = gd.propose_change(
            db, manuscript, args.name, spec["old"], spec["new"],
            spec.get("note", ""), service=service, docs_service=docs_service)
        print(f"Proposed on {result['file']} — the change is visible "
              "in-context (old struck through, new in green); the author "
              "approves in-thread or in chat.")
        return
    if args.action == "decide":
        from . import gdocs as gd
        from .llm import LLMClient

        if not args.name or not (args.approve or args.decline):
            sys.exit("usage: doc decide <comment-id> --approve|--decline "
                     '[--reason "why"]')
        config = _load_config(args)
        result = gd.decide_thread(
            db, manuscript, args.name,
            "approve" if args.approve else "decline",
            reason=args.reason,
            service=gd.get_service(config, args.workspace),
            docs_service=gd.get_docs_service(config, args.workspace),
            llm=LLMClient(config))
        print(f"Thread {result['state']} ({result['signal']}).")
        return
    if args.action == "list":
        listing = docs.list_docs(db, manuscript)
        if not listing["active"] and not listing["retired"]:
            print("No documents in the manuscript yet. Create one: doc add <name>")
            return
        from .gdocs import doc_status

        links = doc_status(db, manuscript)
        print(ui.bold("Documents:"))
        for doc in listing["active"]:
            concepts = ui.dim(" — introduces: " + ", ".join(doc["concepts"][:6])
                              + (f", … +{len(doc['concepts']) - 6}" if len(doc["concepts"]) > 6 else "")) \
                if doc["concepts"] else ""
            link = links.get(doc["file"], {})
            cloud = ""
            master_id = links.get("_master_id")
            if isinstance(link, dict) and link.get("tab_id") and master_id:
                from .gdocs import tab_url

                marker = ui.yellow("[checked out to Google Docs]") if link.get("checked_out") \
                    else ui.dim("[tab]")
                cloud = f"  {marker} {ui.dim(ui.link(tab_url(master_id, link['tab_id'])))}"
            print(f"  {doc['file']}  ({doc['paragraphs']} paragraph(s)){concepts}{cloud}")
        from .gdocs import ILLUS_DISPLAY_PREFIX, prompt_links, tab_url

        prompts = prompt_links(links)
        if prompts and links.get("_master_id"):
            print(ui.bold("Illustration prompts:")
                  + ui.dim("  (editable in the Doc's 'illustrations' tabs)"))
            for name, entry in sorted(prompts.items()):
                print(f"  {ILLUS_DISPLAY_PREFIX}{name}  "
                      + ui.dim(ui.link(tab_url(links["_master_id"],
                                               entry["tab_id"]))))
        if listing["retired"]:
            print(ui.bold("Retired:") + ui.dim(f"  (in {docs.RETIRED_DIR}/, invisible to observation)"))
            for name in listing["retired"]:
                print(f"  {name}" + ui.dim(f"  [revive: doc revive {name}]"))
        return

    if args.action == "open":
        # Open the linked Google Doc directly — immune to terminal link
        # handling quirks (integrated terminals, dialogs, etc.).
        from .gdocs import doc_status

        if not args.name:
            sys.exit("usage: doc open <file>")
        links = doc_status(db, manuscript)
        matches = {rel: e for rel, e in links.items()
                   if not rel.startswith("_") and args.name.lower() in rel.lower()
                   and isinstance(e, dict) and e.get("tab_id")}
        from .gdocs import ILLUS_DISPLAY_PREFIX, prompt_links

        matches.update({ILLUS_DISPLAY_PREFIX + name: e
                        for name, e in prompt_links(links).items()
                        if args.name.lower() in name.lower()
                        and e.get("tab_id")})
        if not matches or not links.get("_master_id"):
            sys.exit(f"error: no tab matching '{args.name}' in the master "
                     "Doc — push it first.")
        if len(matches) > 1:
            sys.exit(f"error: '{args.name}' is ambiguous: {', '.join(matches)}")
        from .gdocs import tab_url

        relpath, entry = next(iter(matches.items()))
        url = tab_url(links["_master_id"], entry["tab_id"])
        import webbrowser

        webbrowser.open(url)
        print(f"Opening {relpath} in your browser: {url}")
        return

    if args.action == "show":
        from .gdocs import doc_status, tab_url

        if not args.name:
            raise SystemExit("usage: authorlm doc show <file>")
        status = doc_status(db, manuscript)
        master = status.get("_master_id")
        hits = {k: v for k, v in status.items()
                if not k.startswith("_") and isinstance(v, dict)
                and args.name.lower() in k.lower()}
        if not hits:
            raise SystemExit(f"error: no file matching '{args.name}' "
                             "('doc list' shows them).")
        for rel, entry in sorted(hits.items()):
            print(ui.bold(rel))
            checked_out = bool(entry.get("checked_out"))
            state = ("CHECKED OUT — the Doc is the working copy" if checked_out
                     else "local file is the working copy")
            print(ui.dim(f"  {state}"))
            if entry.get("tab_id") and master:
                print(f"  url: {tab_url(master, entry['tab_id'])}")
            elif entry.get("doc_id"):
                print("  url: https://docs.google.com/document/d/"
                      f"{entry['doc_id']}/edit")
            else:
                print(ui.dim("  not linked to a Doc yet — 'doc push' links it"))
            if entry.get("pushed_hash"):
                print(ui.dim(f"  pushed_hash: {entry['pushed_hash']}"))
        return

    if args.action in ("diff", "merge", "resolve-comments"):
        _doc_road_verb(db, manuscript, args)
        return

    if args.action == "read":
        _doc_read(db, manuscript, args)
        return

    if args.action in ("push", "pull"):
        from . import gdocs

        if args.rebuild and not (args.action == "push" and args.name):
            # Opt-in to orphaning is per tab, named: a bare --rebuild
            # would orphan every comment in the manuscript.
            sys.exit("--rebuild takes one file: 'doc push <file> "
                     "--rebuild' (it orphans that tab's comments)")
        _ensure_session(db, manuscript)
        config = _load_config(args)
        try:
            # push/pull never open a consent browser — 'doc auth' is the
            # single interactive doorway.
            service = gdocs.get_service(config, args.workspace, interactive=False)
            docs_service = gdocs.get_docs_service(config, args.workspace,
                                                  interactive=False)
        except ValueError as err:
            sys.exit(f"error: {err}")
        try:
            if args.action == "push":
                # One tab per file in a single master Doc; no file argument
                # pushes the whole manuscript. The Reader load is not a
                # target: it is recomputed into the `manifest` tab on every
                # push, single-file pushes included (gdocs.ensure_master).
                targets = ([args.name] if args.name
                           else gdocs._reading_order_files(
                               gdocs.manuscript_bridge(manuscript)))
                normalized_any = False
                result = None
                for target in targets:
                    result = gdocs.push_doc(db, manuscript, target,
                                            title=args.title, service=service,
                                            docs_service=docs_service,
                                            rebuild=(args.rebuild
                                                     and target == args.name),
                                            guard=True)
                    normalized_any = normalized_any or result["locally_normalized"]
                    print(f"Pushed {result['relpath']} → tab "
                          f"{ui.dim(ui.link(result['url']))}")
                    _print_held(result)
                if normalized_any:
                    print(ui.dim("Some files were normalized locally first "
                                 "(canonical markdown)."))
                    cmd_collect(args)
                if not args.name:
                    # Full push mirrors _illustrations/prompts/ into the
                    # reserved 'illustrations' tab tree (changed-only).
                    try:
                        prom = gdocs.push_prompt_tabs(db, manuscript,
                                                      service, docs_service)
                    except Exception as err:  # never fatal to a push
                        prom = {"error": str(err)}
                    if prom.get("error"):
                        print(ui.yellow("warning: illustration prompt sync "
                                        f"failed ({prom['error']})"))
                    else:
                        done = [f"{len(prom['created'])} tab(s) created"
                                if prom.get("created") else "",
                                f"{len(prom['updated'])} updated"
                                if prom.get("updated") else "",
                                f"{len(prom['pruned'])} pruned"
                                if prom.get("pruned") else ""]
                        done = [d for d in done if d]
                        if done:
                            print("Illustration prompts: " + ", ".join(done)
                                  + ".")
                        for name, actual in prom.get("renamed", []):
                            print(ui.yellow(
                                f"warning: the prompt tab for {name} is "
                                f"titled '{actual}' — rename it back (tab "
                                "titles must stay exact filenames)."))
                        if prom.get("unknown"):
                            print(ui.dim(
                                "Ignoring hand-made tab(s) under "
                                "'illustrations': "
                                + ", ".join(prom["unknown"])
                                + " (prompt files are born via "
                                "'illus externalize')."))
                try:
                    sync = gdocs.sync_tab_structure(db, manuscript,
                                                    docs_service)
                except Exception as err:  # sync must never break a push
                    sync = {"skipped": f"tab-structure sync failed ({err})"}
                if sync.get("moved"):
                    print(f"Repositioned {sync['moved']} tab(s) to match "
                          "toc.toml's order and hierarchy.")
                elif sync.get("skipped") and "pull first" in sync["skipped"]:
                    print(ui.yellow(f"Tab order not synced: {sync['skipped']}."))
                print(f"Master Doc: "
                      f"{ui.link(gdocs.tab_url(result['doc_id']))}")
                print(ui.yellow("Checked out to Google Docs — edit there, "
                                "then 'doc pull'. Avoid local edits meanwhile."))
                if args.open:
                    import webbrowser

                    webbrowser.open(gdocs.tab_url(result["doc_id"]))
            else:
                # Snapshot before the pull can overwrite anything
                # (BUG-1 / A2): a base-less mapped file's pull is
                # destructive, and this is the recovery point.
                with contextlib.redirect_stdout(io.StringIO()):
                    api.collect(db, manuscript, config, source="pre-doc-pull")
                with contextlib.redirect_stdout(io.StringIO()):
                    carried = api.carry_tab_renames(db, manuscript, config,
                                                    docs_service)
                for done in carried["renamed"]:
                    print(ui.green(f"Renamed {done['from']} → {done['to']}")
                          + " to match its Doc tab; its records followed.")
                    for item in done["left"]:
                        print(ui.yellow("  left under the old name: "
                                        f"{item}"))
                for left in carried["declined"]:
                    print(ui.yellow(
                        f"warning: the tab for {left['file']} is now titled "
                        f"'{left['title']}', and the file was not renamed: "
                        f"{left['reason']}. Nothing was pulled for it."))
                # `doc pull <old name>` still means the chapter just renamed.
                was_named = [done["to"] for done in carried["renamed"]
                             if args.name
                             and args.name.lower() in done["from"].lower()]
                if len(was_named) == 1:
                    try:
                        gdocs._resolve(gdocs.manuscript_bridge(manuscript),
                                       args.name)
                    except LookupError:
                        args.name = was_named[0]
                result = gdocs.pull_doc(db, manuscript, args.name or None,
                                        service=service, force=args.force,
                                        with_comments=not args.no_comments,
                                        docs_service=docs_service)
                for relpath in result.get("adopted", []):
                    print(ui.green(f"New essay imported from Doc tab: "
                                   f"{relpath} — add it to toc.toml."))
                for relpath in result.get("unterminated", []):
                    print(ui.yellow(f"warning: {relpath} was not pulled: a form in "
                                    "its tab lost a marker (<<, >>, {{ or }}). Mend "
                                    "or remove that form in the Doc, then pull again."))
                for relpath in result.get("readopted", []):
                    print(f"Relinked Doc tab for {relpath} (tab was "
                          f"recreated or the mapping was lost).")
                told = {left["file"] for left in carried["declined"]}
                for old, new in result.get("renamed", []):
                    if old in told:
                        continue
                    print(ui.yellow(
                        f"warning: the tab for {old} is now titled '{new}'. "
                        "Rename it back, or turn document ids on and pull "
                        "again to rename the file: authorlm manuscript set "
                        f"--document-ids on -m {manuscript['name']}"))
                for title in result.get("ambiguous_tabs", []):
                    print(ui.yellow(f"warning: duplicate/ambiguous tab "
                                    f"'{title}' left untouched — resolve it "
                                    "by hand in the Doc."))
                if result.get("tabs_error"):
                    print(ui.yellow("warning: tab reconciliation skipped "
                                    f"({result['tabs_error']})"))
                if result.get("container_renamed"):
                    expected, actual = result["container_renamed"]
                    print(ui.yellow(f"warning: the container tab was renamed "
                                    f"'{actual}' — its name is protected; "
                                    f"rename it back to '{expected}'."))
                if result.get("container_pending"):
                    names = ", ".join(result["container_pending"])
                    print(ui.yellow(f"One-time drags needed: move {names} "
                                    "under the container tab in the Doc "
                                    "(the API cannot move root-level tabs)."))
                if result.get("ignored_tabs"):
                    print(ui.dim("Ignoring non-manuscript tab(s): "
                                 + ", ".join(result["ignored_tabs"])))
                for name, actual in result.get("prompt_renamed", []):
                    print(ui.yellow(f"warning: the prompt tab for {name} is "
                                    f"now titled '{actual}' — untouched; "
                                    "rename it back (tab titles must stay "
                                    "exact filenames)."))
                if result.get("prompt_unknown"):
                    print(ui.dim("Ignoring hand-made tab(s) under "
                                 "'illustrations': "
                                 + ", ".join(result["prompt_unknown"])
                                 + " (prompt files are born via "
                                 "'illus externalize')."))
                if result.get("toc_updated"):
                    print(ui.green("toc.toml updated from the Doc's tab "
                                   "order/hierarchy."))
                if result.get("toc_ahead"):
                    print("toc.toml is ahead of the Doc's tab order — the "
                          "next 'doc push' will reposition the tabs.")
                if result.get("toc_conflict"):
                    print(ui.yellow("TOC order conflict: toc.toml and the "
                                    "Doc's tab order both changed "
                                    f"({result['toc_conflict']}) — reorder "
                                    "one side to match the other, then "
                                    "pull or push."))
                    _print_toc_pairs(result.get("toc_conflict_pairs") or {})
                for relpath in result.get("forced", []):
                    print(ui.yellow(f"--force: {relpath} took the Doc's version "
                                    "over its local edits (they stay in "
                                    "version history)."))
                for relpath in result["changed"]:
                    print(f"Pulled {relpath} from its tab (normalized).")
                for relpath, refs in (result.get("dangling_images")
                                      or {}).items():
                    print(ui.yellow(
                        f"warning: {relpath} carried {len(refs)} pasted "
                        "image(s) the Doc bridge cannot transport "
                        f"({', '.join(sorted(set(refs)))}) — stripped. "
                        "Images belong in _illustrations/ via "
                        "[Illustration: …] tags."))
                for relpath in result.get("pruned", []):
                    print(f"Dropped the Doc link for {relpath}: its tab is "
                          "gone and the file is retired or deleted.")
                for relpath in result["missing"]:
                    print(ui.yellow(f"warning: no tab found for {relpath} — "
                                    "was its tab renamed? Tab titles must "
                                    "stay exact filenames."))
                for relpath in result["conflicts"]:
                    print(ui.yellow(
                        f"CONFLICT: {relpath} changed both locally and in its "
                        f"tab — untouched. 'doc merge {relpath}' merges both "
                        "against the pushed base into a draft ('doc diff' "
                        "shows each side); 'doc pull --force' would discard "
                        "the local edits."))
                for relpath in result.get("local_ahead", []):
                    print(f"{relpath}: local file is ahead (its tab is "
                          f"unchanged since the last push) — kept local. "
                          f"'doc push {relpath}' refreshes the tab.")
                for relpath in result.get("marked", []):
                    print(ui.yellow(
                        f"MID-SETTLE: {relpath} carries staged "
                        f"<<old>>{{{{new}}}} forms on disk — untouched. "
                        f"Pulling would discard the resolve. Finalize it "
                        f"('filter resolve {relpath}') or put the original "
                        f"text back ('filter unmark {relpath}')."))
                for relpath in result.get("strip_unparsable", []):
                    print(ui.yellow(
                        f"HELD: the tab for {relpath} came back with the "
                        f"comic strip's panels run together (fewer panels, "
                        f"or a panel with no lines), so pulling it would "
                        f"break the strip. Untouched, and --force does not "
                        f"reach past this. Push the file again to mend the "
                        f"tab ('doc push {relpath}'), and add or remove "
                        f"panels and lines in the strip editor."))
                for relpath in result.get("sidecar_unparsable", []):
                    print(ui.yellow(
                        f"REFUSED: the tab for {relpath} came back with no "
                        f"table rows at all, and the local file has some — "
                        f"a Docs export that mangled the table would "
                        f"destroy the dictionary. Untouched, and --force "
                        f"does not reach past this. Fix the table in the "
                        f"Doc (it must stay a table) and pull again."))
                if result["changed"]:
                    print("Collecting:")
                    cmd_collect(args)
                elif (not result["conflicts"] and not result["missing"]
                      and not result.get("local_ahead")
                      and not result.get("marked")
                      and not result.get("sidecar_unparsable")
                      and not result.get("strip_unparsable")):
                    scope = (f"Tab for {args.name}" if args.name
                             else "All tabs")
                    print(f"{scope} identical to local files — clean round "
                          "trip, nothing to collect.")
                _print_comment_harvest(result)
                _reconcile_after_pull(db, manuscript, args.name, service,
                                      docs_service)
                print(ui.dim("Checkouts cleared — local editing is safe again."))
                if result["missing"]:
                    # A tab that could not be read is a failed pull, never
                    # a clean one: the exit code says so, so a script or an
                    # agent cannot read "nothing came down" as "nothing
                    # changed" (2026-10-26, when Google's export dropped
                    # the tab titles and every pull exited 0).
                    sys.exit("error: nothing pulled for "
                             f"{', '.join(result['missing'])}: its tab was "
                             "not found in the Doc's export. 'doc list' "
                             "shows the tabs; tab titles must stay exact "
                             "filenames.")
        except (LookupError, FileExistsError, ValueError) as err:
            sys.exit(f"error: {err}")
        return

    if args.action == "create-manuscript":
        from . import drive_upload
        from . import gdocs

        service = None
        try:
            service = gdocs.get_service(_load_config(args), args.workspace,
                                        interactive=False)
        except ValueError:
            pass
        try:
            result = drive_upload.export_manuscript(
                db, manuscript, service=service, title=args.title)
        except LookupError as err:
            sys.exit(f"error: {err}")
        print(f"Combined {len(result['files'])} file(s) → {result['path']}")
        if result["unlisted"]:
            print(ui.yellow(
                "Files missing from toc.toml were appended alphabetically: "
                + ", ".join(result["unlisted"])
            ))
        if result["doc_id"]:
            verb = "Created" if result["created"] else "Updated"
            print(f"{verb} Google Doc '{result['doc_title']}': "
                  f"{ui.link(result['url'])}")
            if args.open:
                import webbrowser

                webbrowser.open(result["url"])
        else:
            print(ui.dim("Google Doc skipped — Drive isn't authorized here "
                         "(run 'doc auth', then re-run)."))
        print(ui.dim("Both artifacts are transient — regenerate anytime with "
                     "'doc create-manuscript'."))
        return

    if args.action == "rename":
        if not args.name or len(args.more) != 1:
            sys.exit("usage: doc rename <file> <new-name> [--dry-run] "
                     "[--force]")
        try:
            result = api.rename_document(
                db, manuscript, _load_config(args), args.name, args.more[0],
                force=args.force, dry_run=args.dry_run)
        except (FileExistsError, LookupError, ValueError) as err:
            sys.exit(f"error: {err}")
        _print_rename(result, dry_run=args.dry_run)
        return

    if not args.name:
        sys.exit(f"usage: doc {args.action} <name>")
    try:
        if args.action == "add":
            text = None
            if args.stdin:
                text = _stdin_text()
                if not (text or "").lstrip().startswith("# "):
                    sys.exit("error: doc add --stdin reads the whole file, "
                             "its first line a '# ' heading. authorlm doc "
                             f"add {args.name} --stdin < file.md")
                if args.title:
                    sys.exit("error: --title names a scaffold's heading; "
                             "with --stdin the text carries its own")
            path = docs.add_doc(manuscript, args.name, title=args.title,
                                after=getattr(args, "doc_after", None),
                                text=text)
            if text is not None:
                # Kept as a version at once: what a caller wrote is what
                # its later comparisons start from (`doc read --at`).
                with contextlib.redirect_stdout(io.StringIO()):
                    api.collect(db, manuscript, _load_config(args),
                                source="doc-add")
            print(f"Created {path.relative_to(manuscript['path'])} "
                  + ui.dim("(scaffold only — the writing is yours)"
                           if text is None else "(text from stdin)"))
            hint = docs.about_the_book_hint(args.name)
            if hint:
                print(ui.yellow(hint))
        elif args.action == "retire":
            path = docs.retire_doc(manuscript, args.name)
            from .gdocs import drop_link
            relpath = str(path.relative_to(Path(manuscript["path"])
                                           / docs.RETIRED_DIR))
            if drop_link(db, manuscript, relpath):
                print(ui.dim(f"Dropped {relpath}'s Doc link — delete its "
                             "tab in the Doc by hand."))
            print(f"Retired to {docs.RETIRED_DIR}/{path.name} — history stays replayable; "
                  "concepts it introduced remain in the graph (retire those separately if wanted).")
        else:  # revive
            path = docs.revive_doc(manuscript, args.name)
            print(f"Revived {path.name}.")
    except (FileExistsError, LookupError, ValueError) as err:
        sys.exit(f"error: {err}")
    cmd_collect(args)  # record the mechanical change as an observation now


def _print_rename(result: dict, dry_run: bool) -> None:
    """The board of `doc rename`: counts and paths, never content."""
    verb = "Would rename" if dry_run else "Renamed"
    print(f"{verb} {result['from']} → {result['to']} "
          + ui.dim(f"(document {result['document']}, same id)"))
    records = sum(result["records"].values())
    carried = "would follow" if dry_run else "followed"
    moved = "would be moved" if dry_run else "moved"
    print(f"  {records} record(s) in {len(result['records'])} place(s) "
          f"{carried} it; {len(result['files'])} file(s) {moved} or "
          "rewritten.")
    for place, n in sorted(result["records"].items()):
        print(ui.dim(f"    {place}: {n}"))
    for path in result["files"]:
        print(ui.dim(f"    {path}"))
    for item in result["left"]:
        print(ui.yellow(f"  left under the old name: {item}"))
    if dry_run:
        print(ui.dim("Nothing was written. Run it without --dry-run to "
                     "rename."))
        return
    if result["tab_title_stale"]:
        print(ui.dim(f"next: authorlm doc push {result['to']}  (its Doc tab "
                     "keeps the old title until a push retitles it; the "
                     "same tab, no new one)"))
    _print_collect_report(result["collect"])


def _print_analysis(summaries: list[dict]) -> None:
    for summary in summaries:
        print(ui.bold(
            f"Analyzed episode '{ui.shorten(summary['intent'], 60)}' "
            f"({summary['transitions']} transition(s)):"
        ))
        for decision in summary["decisions"]:
            print(f"  • {decision['action']}")
            if decision["pattern"]:
                print(ui.dim(f"    ↳ pattern: \"{decision['pattern']}\""))
        for statement, note in summary["beliefs"]:
            print(f"  {ui.cyan('belief')} \"{ui.shorten(statement, 70)}\" — {note}")
        if summary["outcome"]:
            print(ui.dim(f"  outcome: {summary['outcome']}"))


def _analyze_closed_episodes(db: Database, manuscript: dict, args) -> None:
    """Run retrospective analysis over newly closed episodes (LLM optional:
    without one, episodes simply stay pending for a later 'analyze')."""
    from .analysis import _pending_episodes, analyze_pending

    llm = LLMClient(_load_config(args))
    pending = _pending_episodes(db, manuscript["id"])
    if not llm.enabled:
        if pending:
            print(ui.dim("Episode analysis needs an LLM — episodes kept pending "
                         "(run 'analyze' once one is configured)."))
        return
    if pending:
        print(ui.dim(
            f"Analyzing {len(pending)} closed episode(s) with the LLM — this "
            "can take a minute; Ctrl-C is safe (unfinished episodes stay "
            "pending)."
        ))
    summaries = analyze_pending(
        db, manuscript, llm,
        progress=lambda i, n, intent: print(
            ui.dim(f"  [{i}/{n}] {ui.shorten(intent, 60)}…"), flush=True),
    )
    if summaries:
        _print_analysis(summaries)
        _report_llm(llm)


def cmd_analyze(args):
    from .analysis import analyze_pending

    db = _open_db(args)
    manuscript = _manuscript(db, args)
    llm = LLMClient(_load_config(args))
    if not llm.enabled:
        sys.exit("error: episode analysis needs an LLM (see README, LLM setup).")
    from .analysis import _pending_episodes

    pending = _pending_episodes(db, manuscript["id"])
    if pending:
        print(ui.dim(f"Analyzing {len(pending)} closed episode(s) — Ctrl-C is "
                     "safe (unfinished episodes stay pending)."))
    summaries = analyze_pending(
        db, manuscript, llm,
        progress=lambda i, n, intent: print(
            ui.dim(f"  [{i}/{n}] {ui.shorten(intent, 60)}…"), flush=True),
    )
    if not summaries:
        print("No episodes awaiting analysis — episodes are analyzed when they "
              "close (intent complete / session end) and never re-analyzed.")
        return
    _print_analysis(summaries)
    _report_llm(llm)


def cmd_shell(args):
    from .shell import run_shell

    db = _open_db(args)
    # The shell is interactive — with several manuscripts, ask instead of
    # erroring like the one-shot commands do.
    if not getattr(args, "manuscript", None):
        rows = db.all("SELECT * FROM manuscripts ORDER BY name")
        if len(rows) > 1:
            print("Manuscripts:")
            for number, row in enumerate(rows, start=1):
                print(f"  [{number}] {row['name']}")
            try:
                choice = input("Which manuscript? > ").strip()
            except EOFError:
                choice = ""
            if choice.isdigit() and 1 <= int(choice) <= len(rows):
                args.manuscript = rows[int(choice) - 1]["name"]
            else:
                match = next((r for r in rows if r["name"] == choice), None)
                if not match:
                    sys.exit("error: pick a number from the list or an exact name.")
                args.manuscript = match["name"]
    manuscript = _manuscript(db, args)
    _expire_idle_session(db, manuscript, args)
    _reconcile_gdocs(db, manuscript, args)
    run_shell(args, db, manuscript)


def cmd_watch(args):
    from .shell import run_watch

    db = _open_db(args)
    manuscript = _manuscript(db, args)
    run_watch(args, manuscript)


def cmd_export_obsidian(args):
    from .obsidian import export_obsidian

    db = _open_db(args)
    manuscript = _manuscript(db, args)
    result = export_obsidian(db, manuscript, args.dir)
    print(
        f"Exported {result['notes']} concept note(s) with {result['links']} "
        f"link(s) to {result['dir']}"
        + (f" (replaced {result['removed']} stale note(s))" if result["removed"] else "")
        + "."
    )
    print("Open the manuscript folder as an Obsidian vault to see the graph. "
          "Folders starting with '_' or '.' are ignored by observation.")


def cmd_completion(args):
    from .completion import generate_bash_completion

    print(generate_bash_completion())


def cmd_manuscripts(args):
    """Hidden helper for tab-completion of -m values."""
    db = _open_db(args)
    for row in db.all("SELECT name FROM manuscripts ORDER BY name"):
        print(row["name"])


def list_ids(db: Database, manuscript: dict, kind: str) -> list[str]:
    """Ids/names offered by tab completion, by kind."""
    from . import docs

    mid = manuscript["id"]
    if kind == "intents":
        return [r["id"] for r in db.all(
            "SELECT id FROM declared_intents WHERE manuscript_id = ? AND status = 'active'",
            (mid,))]
    if kind == "beliefs":
        return [r["id"] for r in db.all(
            "SELECT id FROM editorial_beliefs WHERE manuscript_id = ? "
            "AND status != 'retired'", (mid,))]
    if kind in ("concepts", "confirmables"):
        names = [r["name"] for r in db.all(
            "SELECT name FROM concept_nodes WHERE manuscript_id = ? AND status != 'retired' "
            "ORDER BY name", (mid,))]
        if kind == "confirmables":
            names += [e["id"] for e in db.all(
                "SELECT id FROM concept_edges WHERE manuscript_id = ? "
                "AND status = 'inferred'", (mid,))]
        return names
    if kind == "edges":
        return [r["id"] for r in db.all(
            "SELECT id FROM concept_edges WHERE manuscript_id = ? "
            "AND status NOT IN ('rejected', 'retired')", (mid,))]
    if kind == "docs":
        return [d["file"] for d in docs.list_docs(db, manuscript)["active"]]
    if kind == "docs-retired":
        return docs.list_docs(db, manuscript)["retired"]
    if kind == "proposals":
        return [r["id"] for r in db.all(
            "SELECT id FROM knowledge_proposals WHERE manuscript_id = ? AND state = 'open'",
            (mid,))]
    return []


def cmd_ids(args):
    """Hidden helper for bash tab-completion of ids and names, one per line."""
    db = _open_db(args)
    try:
        manuscript = _manuscript(db, args)
    except SystemExit:
        return  # no manuscript resolvable → no candidates
    values = list_ids(db, dict(manuscript), args.kind)
    if values:
        print("\n".join(values))


def cmd_help(args):
    from .shell import print_command_help

    print_command_help(args.topic, in_shell=False)


def cmd_plan(args):
    from . import api

    db = _open_db(args)
    manuscript = _manuscript(db, args)
    result = api.get_plan(db, manuscript)
    if not result["items"]:
        print("Nothing to plan — every non-reference concept is realized. "
              "Declare new concepts or intents to grow the plan.")
        return
    print(ui.bold(f"Writing plan ({len(result['items'])} item(s), "
                  "prerequisites first):"))
    for number, item in enumerate(result["items"], start=1):
        print(f"\n{ui.bold(f'[{number}]')} Introduce '{ui.bold(item['concept'])}' "
              f"({item['kind']}) — {item['placement']}")
        for reason in item["reasons"]:
            print(ui.dim(f"    • {reason}"))
        if item["write_first"]:
            print(ui.yellow("    write first: " + ", ".join(item["write_first"])))
        if item["precedent"]:
            print(ui.dim(f"    precedent — {item['precedent']['label']}: "
                         + "; then ".join(item["precedent"]["actions"])))
    if result["toc_unlisted"]:
        print(ui.yellow("\nNote: files missing from toc.toml: "
                        + ", ".join(result["toc_unlisted"])))


def cmd_proposal(args):
    from . import proposals as prop

    db = _open_db(args)
    manuscript = _manuscript(db, args)
    mid = manuscript["id"]

    if args.action == "show":
        if not args.id:
            sys.exit("usage: authorlm proposal show <id-prefix>")
        found = api.list_proposals(db, manuscript, proposal_id=args.id)["open"]
        if not found:
            sys.exit(f"error: no open proposal matching '{args.id}'.")
        for row in found:
            summary, details = prop.describe(row)
            print(ui.bold(f"[{row['id']}] ({row['kind']}) {summary}"))
            print(ui.dim(f"  target: {row['target']}  ·  state: {row['state']}"
                         f"  ·  raised: {row['created_at'][:19]}"
                         f"  ·  source: {row['source']}"))
            for line in details:
                print(f"  {line}")
            print(ui.dim("\n  → proposal accept|dismiss "
                         f"{row['id'][:8]} [--why \"...\"]"))
        return

    if args.action == "dedupe":
        from . import loop as _loop
        from collections import defaultdict

        rows = prop.open_proposals(db, mid)
        groups = defaultdict(list)
        for r in rows:
            groups[(r["kind"], r["target"])].append(r)
        folded_now, shown = 0, 0
        for (kind, _t), items in groups.items():
            spec = _loop.REGISTRY.get(f"proposals/{kind}")
            if spec is None:
                continue
            kept = []
            for r in items:
                text = spec.dedupe_text(r)
                hit = _loop.near_duplicate(text, kept)
                if not hit:
                    kept.append((r["id"], text))
                    continue
                folded_now += 1
                if shown < 12:
                    prior = next(x for i, x in kept if i == hit[0])
                    print(f"  [{hit[1]:.2f}] keep [{hit[0][:8]}] "
                          f"{prior[:88]}")
                    print(ui.dim(f"         fold [{r['id'][:8]}] {text[:88]}"))
                    shown += 1
                if args.apply:
                    meta = loads(r.get("metadata"), {}) or {}
                    meta.update(by="firewall", law=None,
                                reason=f"restates {hit[0]} ({hit[1]:.2f})")
                    db.update("knowledge_proposals", r["id"],
                              {"state": "dismissed",
                               "metadata": json.dumps(meta)})
        if folded_now > shown:
            print(ui.dim(f"  … and {folded_now - shown} more"))
        verb = "folded" if args.apply else "would fold"
        print(f"\n{verb} {folded_now} of {len(rows)} open proposal(s) as "
              f"restatements (threshold {_loop.NEAR_DUPLICATE}).")
        if not args.apply and folded_now:
            print(ui.dim("  → 'proposal dedupe --apply' to fold them. This is "
                         "the firewall applied to the EXISTING backlog; new "
                         "proposals are screened at creation."))
        return

    if args.action == "reconcile":
        report = api.reconcile_proposals(db, manuscript,
                                         apply=not args.dry_run)
        head = f"{'would settle' if args.dry_run else 'settled'}"
        for kind, st in sorted(report["by_kind"].items()):
            print(f"  {kind:<20} considered {st['considered']:>4}  "
                  f"satisfied {st['satisfied']:>4}  orphan {st['orphan']:>3}  "
                  f"re-based {st['stale']:>4}  live {st['live']:>4}")
        n = len(report["satisfied"]) + len(report["orphan"])
        print(f"\n{head} {n} proposal(s) the world had already answered; "
              f"re-based {len(report['stale'])} against the note as it now "
              f"stands.")
        if report["stale"]:
            print(ui.dim("  re-based proposals are NOT dismissed — some are "
                         "regressions that only look like improvements "
                         "against the base they carried."))
        print(f"still open: {report['still_open']}")
        return

    if args.action == "screen":
        llm = LLMClient(_load_config(args))
        def _progress(done, total, cuts):
            print(ui.dim(f"    …{done}/{total} screened, {cuts} cut"),
                  flush=True)

        report = api.screen_proposals(db, manuscript, llm,
                                      on_batch=_progress)
        for key, stat in report["by_queue"].items():
            print(f"  {key}: considered {stat['considered']}, "
                  f"cut {stat['cut']}")
        if not report["cut"]:
            print(ui.dim("Nothing cut — the screen only acts on law it can "
                         "name, and none applies yet. Beliefs reach "
                         "'validated' after two supporting explanations "
                         "('belief list')."))
        else:
            print(ui.yellow(f"\n{len(report['cut'])} proposal(s) folded away. "
                            "'proposal list' shows them grouped by the belief "
                            "that cut them; accepting one there tells the "
                            "system that belief is wrong."))
        print(f"still open: {report['still_open']}")
        _report_llm(llm)
        return

    if args.action == "list":
        if getattr(args, "belief", None):
            expanded = api.list_proposals(db, manuscript, belief=args.belief)
            if not expanded["proposals"]:
                print(f"No proposals folded by '{args.belief}'.")
                return
            print(ui.bold(f"{expanded['count']} proposal(s) folded by "
                          f"{args.belief}:"))
            for row in expanded["proposals"]:
                summary, details = prop.describe(row)
                print(f"  [{row['id'][:8]}] {summary}")
                for line in details:
                    print(ui.dim(f"      {line[:150]}"))
            print(ui.dim("\n  → 'proposal accept <id>' if the screen was "
                         "wrong; that is what retracts the belief."))
            return
        rows = prop.open_proposals(db, mid)
        folds = []
        from . import loop as _loop

        for spec in _loop.REGISTRY.values():
            if spec.table == "knowledge_proposals":
                folds.extend(_loop.folded(db, mid, spec))
        if folds:
            print(ui.bold("Folded by the screen (not shown above):"))
            for f in folds:
                blessed = "ratified" if f["accepted"] else "unblessed belief"
                print(ui.dim(f"  [{f['law'][:8]}] {f['count']:>3} × "
                             f"\"{f['statement'][:70]}\" ({blessed})"))
            print(ui.dim("  → 'proposal list --belief <id>' to expand · "
                         "accepting one contradicts that belief"))
            print()
        if not rows:
            print("No open proposals. They arise when new material conflicts "
                  "with settled knowledge (edited definitions, retired concepts "
                  "recurring, rejected relationships argued again).")
            return
        print(ui.bold(f"Open proposals ({len(rows)}):"))
        # Q/note-group: several open note_update rows on the same concept
        # are shown together as one entry with every candidate note, not as
        # N separate lines — see proposals.group_open. Storage is untouched;
        # accept/dismiss still take an individual candidate's own id.
        for row in prop.group_open(rows):
            summary, _ = prop.describe(row)
            label = (f"{len(row['members'])} candidates" if row["kind"] == "note_update_group"
                     else row["id"][:8])
            print(f"  [{label}] ({row['kind']}) {summary}")
        print(ui.dim("  → proposal review (interactive) · "
                     "proposal accept|dismiss <id>"))
        return

    if args.action == "review":
        import textwrap

        raw_rows = prop.open_proposals(db, mid)
        if not raw_rows:
            print("No open proposals to review.")
            return
        # Q/note-group: several open note_update rows on the same concept
        # review as ONE turn with every candidate note on the table, not as
        # N separate turns — see proposals.group_open. Nothing is auto-
        # picked: the author chooses a candidate by number.
        rows = prop.group_open(raw_rows)
        print(f"{len(raw_rows)} open proposal(s).")
        print(ui.dim("Keys: [k]eep (adopt)  [e]dge (alias → generalizes)  "
                     "[r]eject (dismiss)  [s]kip (or Enter)  [x] quit  "
                     "(grouped notes: type a candidate number to adopt it)"))
        adopted = dismissed = skipped = 0
        for index, row in enumerate(rows, start=1):
            summary, details = prop.describe(row)
            members = row["members"] if row["kind"] == "note_update_group" else None
            print(f"{ui.dim(f'[{index}/{len(rows)}]')} ({ui.cyan(row['kind'])}) "
                  f"{ui.bold(summary)}")
            for line in details:
                print(ui.dim(textwrap.fill(
                    line, width=ui.term_width(),
                    initial_indent="    ", subsequent_indent="      ",
                )))
            while True:
                try:
                    choice = input("> ").strip().lower()
                except EOFError:
                    choice = "x"
                if members and choice.isdigit() and 1 <= int(choice) <= len(members):
                    chosen = members[int(choice) - 1]
                    print(f"  {ui.green(prop.adopt(db, mid, chosen))}")
                    adopted += 1
                    break
                if choice in ("k", "keep", "adopt", "accept"):
                    if members:
                        print(ui.dim(f"  ? {len(members)} candidates on the table — "
                                     "type a number (1-"
                                     f"{len(members)}) to adopt one"))
                        continue
                    print(f"  {ui.green(prop.adopt(db, mid, row))}")
                    adopted += 1
                    break
                if choice in ("e", "edge") and row["kind"] == "alias":
                    print(f"  {ui.cyan(prop.demote_to_edge(db, mid, row))}")
                    adopted += 1
                    break
                if choice in ("r", "reject", "dismiss"):
                    if members:
                        for member in members:
                            print(f"  {ui.yellow(prop.dismiss(db, mid, member))}")
                        dismissed += len(members)
                    else:
                        print(f"  {ui.yellow(prop.dismiss(db, mid, row))}")
                        dismissed += 1
                    break
                if choice in ("s", "skip", ""):
                    skipped += len(members) if members else 1
                    break
                if choice in ("x", "quit"):
                    for remaining in rows[index - 1:]:
                        skipped += (len(remaining["members"])
                                    if remaining["kind"] == "note_update_group" else 1)
                    print(f"Proposals: adopted {adopted}, dismissed {dismissed}, "
                          f"skipped {skipped}.")
                    return
                hint = "  ? use k / e / r / s / x"
                if members:
                    hint += f" — or a number 1-{len(members)}"
                print(ui.dim(hint))
        print(f"Proposals: adopted {adopted}, dismissed {dismissed}, skipped {skipped}.")
        return

    # accept / dismiss by id
    row = _find_by_prefix(db, "knowledge_proposals", args.id, mid)
    if row["state"] != "open":
        sys.exit(f"error: proposal is already {row['state']}.")
    if args.action == "accept":
        print(prop.adopt(db, mid, dict(row)))
    elif args.action == "edge":
        print(prop.demote_to_edge(db, mid, dict(row)))
    else:
        print(prop.dismiss(db, mid, dict(row), reason=args.why))


def cmd_comic(args):
    """Comic strips (comic.py, comic_page.py): the same work the strip editor
    does, for a terminal or an agent. The editor's balloons and export live
    only on the page, which letters in the browser."""
    import json as _json
    from . import comic, comic_page

    db = _open_db(args)
    manuscript = dict(_manuscript(db, args))
    ws = getattr(args, "workspace", None)
    p = list(args.params or [])

    def call(method, **params):
        return comic_page.dispatch(method, {"manuscript": manuscript["name"], **params},
                                   workspace=ws, inline=True)

    if args.action == "list":
        info = call("series")
        for s in info["strips"]:
            print(f"{s['stem']}  {s['title']}  ({s['state']})")
        return
    if args.action == "new":
        if len(p) < 2:
            raise SystemExit('comic new "<title>" <exchange.txt>')
        out = call("newStrip", title=p[0], exchange=Path(p[1]).read_text(encoding="utf-8"))
        print(f"Created {out['stem']}.md")
        return
    if not p:
        raise SystemExit(f"comic {args.action} needs the strip's stem")
    stem = p[0]
    if args.action == "draft":
        job = call("draft", stem=stem)
        r = job["result"] or {}
        print(f"Draft {job['state']}" + (f": {job['error']}" if job["error"] else
              f": {r['takes']} takes written into {stem}.md; review "
              + (f"added {r.get('options', 0)} rewrite take(s)" if r.get("review") == "done"
                 else str(r.get("review")))))
    elif args.action == "review":
        job = call("review", stem=stem)
        r = job["result"] or {}
        print(f"Review {job['state']}" + (f": {job['error']}" if job["error"] else
              f": the {r['target']} reviewed into {stem}.md (## Review), "
              f"{r['options']} rewrite take(s) added"))
    elif args.action == "pick":
        out = call("pickTake", stem=stem, take=int(p[1]))
        print(f"Take {out['picked']} is the strip ({out['panels']} panels)")
    elif args.action == "render":
        if len(p) < 2 or not p[1].isdigit() or int(p[1]) < 1:
            raise SystemExit("comic render needs a panel number, counting from 1")
        job = call("render", stem=stem, panel=int(p[1]) - 1, note=args.note or "",
                   count=args.count)
        print(f"Render {job['state']}" + (f": {job['error']}" if job["error"] else
              f": {', '.join(job['result']['written'] or [])}"))
    elif args.action == "check":
        findings = call("check", stem=stem, final=args.final)
        for f in findings:
            print(f"[{f['level']}] {f['where']}: {f['text']}")
        if not findings:
            print("No findings.")
    elif args.action == "publish":
        out = call("publish", stem=stem, dryRun=not args.live)
        print(_json.dumps(out, indent=1, ensure_ascii=False))


def cmd_style(args):
    db = _open_db(args)
    manuscript = _manuscript(db, args)
    try:
        if args.action == "guides":
            overview = api.style_overview(db, manuscript)
            if not overview["guides"]:
                print("No style guides yet. Create one: "
                      "style guide \"House style\"")
                return
            print(ui.bold("Style guides:"))
            for guide in overview["guides"]:
                parent = f" ← {guide['parent']}" if guide["parent"] else " (root)"
                print(f"  [{guide['id'][:8]}] {guide['name']}{parent} — "
                      f"{guide['elements']} element(s)")
            if overview["attachments"]:
                print(ui.bold("Attachments:"))
                for a in overview["attachments"]:
                    print(f"  {a['file']} → {a['guide']}")
            if overview["defaults"]:
                print(ui.bold("Workspace defaults (library/style-defaults.toml):"))
                for d in overview["defaults"]:
                    by = (f" — displaced by {', '.join(i[:8] for i in d['displaced_by'])}"
                          if d["displaced_by"] else "")
                    print(f"  [{d['id']}] {d['statement'][:70]}…{by}")
        elif args.action == "guide":
            row = api.define_style_guide(db, manuscript, args.params[0],
                                         parent=args.parent)
            parent = f" (parent: {args.parent})" if args.parent else " (root)"
            print(f"Style guide [{row['id'][:8]}] '{row['name']}'{parent}")
        elif args.action == "attach":
            result = api.attach_style(db, manuscript, args.params[0], args.params[1])
            print(f"{result['file']} now follows '{result['guide']}'.")
        elif args.action == "add":
            row = api.add_style_law(
                db, manuscript, args.params[0], args.params[1],
                guide_name=args.guide, file=args.file,
                notes=args.notes, overrides=args.overrides,
            )
            scope = args.guide or f"{args.file} (file-local)"
            print(f"Style element [{row['id'][:8]}] ({row['aspect']}, {scope}): "
                  f"{row['statement']}")
        elif args.action == "show":
            result = api.style_show(db, manuscript, args.params[0])
            if not result["elements"]:
                print(f"No style elements govern {args.params[0]}.")
                return
            print(ui.bold(f"Effective style for {result['file']} "
                          f"({len(result['elements'])} element(s), nearest first):"))
            for element in result["elements"]:
                if element.get("default"):
                    where = "workspace default"
                elif element["file"]:
                    where = f"{element['file']} (file-local)"
                else:
                    guide_row = db.one("SELECT name FROM style_guides WHERE id = ?",
                                       (element["guide_id"],))
                    where = guide_row["name"] if guide_row else "?"
                shown = element["id"] if element.get("default") else element["id"][:8]
                print(f"  [{shown}] ({element['aspect']}, {where}) "
                      f"{element['statement']}")
                if element["notes"]:
                    print(ui.dim(f"      {element['notes']}"))
                line = _style_provenance(db, manuscript, element)
                if line:
                    print(ui.dim(f"      {line}"))
        elif args.action == "retire":
            result = api.retire_style_law(db, manuscript, args.params[0],
                                          reason=args.why,
                                          replaced_by=args.replaced_by)
            print(f"Retired style element: {result['statement']}")
        elif args.action == "unretire":
            result = api.unretire_style_law(db, manuscript, args.params[0],
                                            reason=args.why)
            print(f"Back in force [{result['id'][:8]}]: {result['statement']}")
        elif args.action == "edit":
            # In place: the id stays (overrides and statements cite it),
            # the version goes up, the earlier wording stays in history.
            row = api.edit_style_law(db, manuscript, args.params[0],
                                     statement=args.statement,
                                     notes=args.notes, aspect=args.aspect,
                                     overrides=args.overrides)
            print(f"Style element [{row['id'][:8]}] v{row['version']} "
                  f"({row['aspect']}): {row['statement']}")
            if row.get("overrides"):
                print(ui.dim(f"      displaces: {row['overrides']}"))
        elif args.action == "guide-move":
            # A guide takes a new parent; its laws and files go with it.
            if not args.parent or len(args.params) != 1:
                sys.exit("usage: style guide-move <guide> --parent NAME")
            out = api.move_style_guide(db, manuscript, args.params[0], args.parent)
            print(ui.green("moved") + f" guide '{out['guide']}': under "
                  f"'{out['from']}' → under '{out['to']}'")
        elif args.action == "guide-rename":
            # Same id, new name: parents, attachments and laws hold the id.
            if len(args.params) != 2:
                sys.exit('usage: style guide-rename <guide> "<new name>"')
            out = api.rename_style_guide(db, manuscript, args.params[0],
                                         args.params[1])
            print(ui.green("renamed") + f" guide '{out['from']}' → "
                  f"'{out['to']}' (id {out['guide']} unchanged)")
        elif args.action == "history":
            for h in api.style_history(db, manuscript, args.params[0]):
                print(f"  {h['at'][:16].replace('T', ' ')} {h['event']} by "
                      f"{h['by']} via {h['actor'] or '?'}")
                d = h["detail"]
                for key, before in (d.get("before") or {}).items():
                    print(ui.dim(f"      {key} was: {before}"))
                    print(ui.dim(f"      {key} now: {d['after'].get(key)}"))
                for key in ("reason", "from", "to", "copy", "copy_of",
                            "replaced_by"):
                    if d.get(key):
                        print(ui.dim(f"      {key}: {d[key]}"))
        elif args.action == "copy":
            if not (args.guide or args.file):
                sys.exit("usage: style copy <id> --guide NAME | --file FILE")
            row = api.copy_style_law(db, manuscript, args.params[0],
                                     guide_name=args.guide, file=args.file)
            print(ui.green("copied") + f" → [{row['id'][:8]}] "
                  + (f"guide '{args.guide}'" if args.guide else f"file {args.file}"))
        elif args.action == "move":
            # Re-scope an element to another guide (or a file). Elements
            # imported at house scope routinely belong to one part.
            if not (args.guide or args.file):
                sys.exit("usage: style move <id> --guide NAME | --file FILE")
            result = api.move_style_law(
                db, manuscript, args.params[0], guide_name=args.guide,
                file=args.file)
            print(ui.green("moved") + f" [{result['id'][:8]}] → "
                  + (f"guide '{result['guide']}'" if result.get("guide")
                     else f"file {result['file']}"))
        elif args.action == "snapshot":
            _style_snapshot(db, manuscript, args)
    except (LookupError, ValueError) as err:
        sys.exit(str(err))


def _style_snapshot(db, manuscript: dict, args) -> None:
    """`style snapshot <name>` takes one; `snapshot list`, `snapshot show
    <name>`, `snapshot restore <name> [--dry-run]` (style_snapshots.py).
    Restore is a write verb; --dry-run prints the same list and changes
    nothing."""
    from . import style_snapshots as ss

    mid = manuscript["id"]
    params = args.params
    verb = params[0] if params and params[0] in ss.VERBS else "take"
    if verb == "list":
        snaps = ss.list_snapshots(db, mid)
        if not snaps:
            print('No style-law snapshots yet. Take one: '
                  'style snapshot <name> --note "..."')
            return
        for s in snaps:
            print(f"  {s['name']} — {s['laws']} law(s), "
                  f"{s['created_at'][:16].replace('T', ' ')} by {s['created_by']}")
            if s["note"]:
                print(ui.dim(f"      {s['note']}"))
        return
    if verb == "take":
        if len(params) != 1:
            sys.exit('usage: style snapshot <name> [--note "..."] | snapshot list '
                     "| snapshot show <name> | snapshot restore <name> [--dry-run]")
        snap = ss.take(db, mid, params[0], note=args.note or "")
        print(ui.green("snapshot") + f" '{snap['name']}': {snap['laws']} active "
              f"law(s) of {manuscript['name']} recorded")
        return
    if len(params) != 2:
        sys.exit(f"usage: style snapshot {verb} <name>"
                 + (" [--dry-run]" if verb == "restore" else ""))
    name = params[1]
    if verb == "show":
        snap = ss.show(db, mid, name)
        print(ui.bold(f"Snapshot '{snap['name']}' of {manuscript['name']}: "
                      f"{len(snap['laws'])} law(s), taken "
                      f"{snap['created_at'][:16].replace('T', ' ')} by "
                      f"{snap['created_by']}"))
        if snap["note"]:
            print(ui.dim(f"  {snap['note']}"))
        counts: dict[str, int] = {}
        for law in snap["laws"]:
            counts[law["status_now"]] = counts.get(law["status_now"], 0) + 1
            now = ("" if law["status_now"] == "active" and not law["changed"]
                   else f" — now {law['status_now']}"
                   + (f", changed: {', '.join(law['changed'])}"
                      if law["changed"] else ""))
            print(f"  [{law['id'][:11]}] v{law['version']} ({law['aspect']}) "
                  f"{law['statement'][:90]}{now}")
        print(ui.dim("  now: " + ", ".join(
            f"{n} {k}" for k, n in sorted(counts.items()))))
        return
    out = ss.restore(db, mid, name, dry_run=args.dry_run)
    head = "would change" if args.dry_run else "changed"
    total = sum(len(out[k]) for k in ("unretire", "edit", "move", "retire"))
    print(ui.bold(f"Restore of '{name}': {head} {total} law(s)"))
    for law in out["unretire"]:
        print(f"  back in force [{law['id'][:11]}] {law['statement'][:80]}")
    for law in out["edit"]:
        print(f"  words put back [{law['id'][:11]}]: {', '.join(law['diff'])}")
        for key, (now, then) in law["diff"].items():
            print(ui.dim(f"      {key} now: {now}"))
            print(ui.dim(f"      {key} then: {then}"))
    for law in out["move"]:
        print(f"  moved back [{law['id'][:11]}] {law['from']} → {law['to']}")
    for law in out["retire"]:
        print(f"  retired [{law['id'][:11]}] (not in the snapshot) "
              f"{law['statement'][:80]}")
    for law in out["left"]:
        print(ui.dim(f"  left alone [{law['id'][:11]}] now {law['status_now']}: "
                     f"{law['statement'][:80]}"))
    if args.dry_run and total:
        print(ui.dim("  dry run: nothing changed; run without --dry-run to restore"))


def _style_provenance(db, manuscript: dict, element: dict) -> str:
    """`style show`'s line under a law changed since it was added: its
    version, the last change (when, by whom, by which road) and, for an
    edit, the earlier statement."""
    if element.get("default"):
        return ""
    from . import styles as st
    hist = st.law_history(db, manuscript["id"], element["id"])
    changes = [h for h in hist if h["event"] != "add"]
    if not changes:
        return ""
    last = changes[-1]
    words = {"edit": "edited", "move": "moved", "unretire": "un-retired",
             "copy": "copied", "retire": "retired"}.get(last["event"], last["event"])
    line = (f"v{element['version']} · {words} {last['at'][:10]} by "
            f"{last['by']} via {last['actor'] or '?'}")
    was = (last["detail"].get("before") or {}).get("statement")
    return line + (f" · was: {was}" if was else "")


def _form_pairs_doctor_check(args) -> dict:
    """`doctor -m <name>`: one manuscript's forms and records, read from
    its Doc (gdocs.form_pairs_check). Only with -m: it reads every tab."""
    from . import gdocs

    db = _open_db(args)
    manuscript = _manuscript(db, args)
    name = f"forms and records ({manuscript['name']})"
    if not gdocs.doc_status(db, manuscript).get("_master_id"):
        return {"name": name, "ok": True, "state": "no Doc",
                "detail": "the manuscript has no master Doc", "fix": ""}
    config = _load_config(args)
    try:
        service = gdocs.get_service(config, args.workspace,
                                    interactive=False)
        docs_service = gdocs.get_docs_service(config, args.workspace,
                                              interactive=False)
        return gdocs.form_pairs_check(db, manuscript, service, docs_service)
    except Exception as err:  # noqa: BLE001 — reported as the check's state
        return {"name": name, "ok": False, "state": "unread",
                "detail": f"could not read the Doc: {err}",
                "fix": "authorlm doc auth"}


def cmd_doctor(args):
    """Each check with its state, detail and fix; exit 1 when one fails.
    Needs no workspace, so it runs before `setup` too."""
    from . import web_pages
    from .engines import claude_headless
    from .workflow import promote

    from . import doc_tabs, publishing_format, remote
    checks = web_pages.doctor_checks() + [claude_headless.doctor_check(),
                                          publishing_format.doctor_check(),
                                          doc_tabs.doctor_check(),
                                          remote.doctor_check()]
    if getattr(args, "workspace", None):
        checks.append(promote.doctor_check(api.db_path(str(_workspace(args)))))
    if getattr(args, "manuscript", None):
        checks.append(_form_pairs_doctor_check(args))
    ok = all(c["ok"] for c in checks)
    if getattr(args, "as_json", False):
        print(json.dumps({"ok": ok, "checks": checks}, indent=2))
    else:
        for c in checks:
            print(f"[{'ok' if c['ok'] else 'FAIL'}] {c['name']}: {c['state']}"
                  f" — {c['detail']}")
            if c["fix"]:
                print(f"       fix: {c['fix']}")
    if not ok:
        sys.exit(1)


def cmd_status(args):
    db = _open_db(args)
    manuscript = _manuscript(db, args)
    mid = manuscript["id"]
    session = ses.active_session(db, mid)
    counts = {"manuscript_versions": _revisions.count_versions(db, mid)}
    counts.update({
        table: db.one(f"SELECT COUNT(*) AS n FROM {table} WHERE manuscript_id = ?", (mid,))["n"]
        for table in (
            "editorial_transitions", "editorial_episodes",
            "declared_intents", "concept_nodes", "concept_edges",
            "editorial_beliefs", "guidance_history", "editorial_reviews", "evidence",
        )
    })
    print(f"Manuscript: {manuscript['name']} ({manuscript['path']})")
    print(f"Session: {'active — ' + session['id'] if session else 'none'}")
    print(
        f"Versions: {counts['manuscript_versions']} | "
        f"Transitions: {counts['editorial_transitions']} | "
        f"Episodes: {counts['editorial_episodes']} | "
        f"Intents: {counts['declared_intents']}"
    )
    print(
        f"Concepts: {counts['concept_nodes']} | Edges: {counts['concept_edges']} | "
        f"Beliefs: {counts['editorial_beliefs']}"
    )
    print(
        f"Guidance: {counts['guidance_history']} | Reviews: {counts['editorial_reviews']} | "
        f"Evidence: {counts['evidence']}"
    )
    from . import improvements as imp
    open_tasks = imp.open_count(db)
    if open_tasks:
        print(ui.dim(f"Improvement tasks: {open_tasks} open (authorlm improve list)"))
    _print_open_workflows(args)


def cmd_requests(args):
    """`authorlm requests`: the runs asked for on the Filters and lenses
    page (runs_page.py). `list` prints each one a session has yet to carry
    out with the verbs that do it; `cancel` takes one off the list. Makes
    no model call and starts no run."""
    from . import runs_page

    db = _open_db(args)
    manuscript = _manuscript(db, args)
    try:
        if args.action == "cancel":
            if not args.id:
                sys.exit("error: requests cancel needs a request id. "
                         "authorlm requests list")
            out = runs_page.cancel(db, manuscript, args.id)
            print(f"Request {out['cancelled']} taken off the list. A run "
                  "already begun is left as it is.")
            return
        rows = runs_page.requests(db, manuscript)
    except (LookupError, ValueError) as err:
        sys.exit(f"error: {err}")
    waiting = [r for r in rows if r["state"] in runs_page.WAITING]
    shown = rows if args.all else waiting
    print(ui.bold(f"{manuscript['name']}: {len(waiting)} run request(s) "
                  f"waiting for a session") + ui.dim(
                      f" ({len(rows) - len(waiting)} further on)"))
    for r in shown:
        print(f"  [{r['id'][:11]}] {r['kind']} {r['name']} on {r['file']}: "
              f"{r['state']}; {r['detail']}")
        if r["state"] in runs_page.WAITING:
            for line in r["commands"]:
                print(ui.dim(f"      {line}"))
    if waiting:
        print(ui.dim("next: carry them out oldest first, one tab's runs one "
                     "after another (each waits for the earlier one's forms "
                     "to be settled)."))
    elif not shown:
        print(ui.dim("next: nothing to do; ask for runs on the page's "
                     "Filters & lenses view."))


def cmd_improve(args):
    """Self-improvement tasks: confirmed tool defects with a structured
    repro. Tool-knowledge only — never surfaces in briefings/guidance."""
    db = _open_db(args)

    if args.action == "add":
        for flag in ("title", "evidence", "given", "observed", "expected"):
            if not getattr(args, flag, None):
                sys.exit(f"error: improve add requires --{flag}")
        manuscript = None
        if getattr(args, "manuscript", None):
            manuscript = _manuscript(db, args)
        else:
            rows = db.all("SELECT * FROM manuscripts")
            manuscript = dict(rows[0]) if len(rows) == 1 else None
        task = api.file_improvement(
            db, title=args.title, evidence=args.evidence, given=args.given,
            observed=args.observed, expected=args.expected,
            manuscript=manuscript,
        )
        print(f"Filed improvement task {task['id']}: {task['title']}")
        return

    if args.action == "list":
        tasks = api.list_improvements(db, args.status or "active")
        if not tasks:
            print("No improvement tasks"
                  + (f" with status '{args.status}'" if args.status else " open") + ".")
            return
        for task in tasks:
            print(f"  [{task['id']}] ({task['status']}) {task['title']}")
            if task["resolution"]:
                print(ui.dim(f"      resolution: {task['resolution']}"))
        return

    if not args.id:
        sys.exit(f"error: improve {args.action} needs a task id (see 'improve list')")

    try:
        if args.action == "show":
            from . import improvements as imp
            task = imp.find_task(db, args.id)
            print(f"[{task['id']}] ({task['status']}) {task['title']}")
            print(f"Filed: {task['created_at']}"
                  + (f"  session: {task['session_id']}" if task["session_id"] else ""))
            print(f"\nEvidence:\n{task['evidence']}")
            print(f"\nGiven: {task['given']}\nObserved: {task['observed']}"
                  f"\nExpected: {task['expected']}")
            if task["resolution"]:
                print(f"\nResolution: {task['resolution']}")
            return

        if args.action == "run":
            result = api.improvement_bundle(db, args.id)
            print(result["bundle"])
            print(ui.dim(f"\n[task {result['task_id']} is now {result['status']} — "
                         "paste the bundle into a Claude Code session in the repo]"),
                  file=sys.stderr)
            return

        # propose | close | dismiss
        result = api.resolve_improvement(db, args.id, args.action, args.note)
        print(f"Task {result['task_id']}: {result['message']}")
    except (LookupError, ValueError) as err:
        sys.exit(str(err))


def cmd_diff(args):
    """Colored unified diff between two collected versions (default: the
    last two), optionally restricted to one file."""
    import difflib

    db = _open_db(args)
    manuscript = _manuscript(db, args)
    versions = _revisions.list_versions(db, manuscript["id"])
    if not versions:
        sys.exit("error: no versions collected yet.")

    numbers, file_filter = [], None
    for param in args.params:
        token = param.lstrip("v")
        if token.isdigit():
            numbers.append(int(token))
        else:
            file_filter = param
    by_no = {v["version_no"]: v for v in versions}
    for number in numbers:
        if number not in by_no:
            sys.exit(f"error: no version v{number} (have v1..v{versions[-1]['version_no']}).")
    if len(numbers) >= 2:
        old_v, new_v = by_no[min(numbers)], by_no[max(numbers)]
    elif len(numbers) == 1:
        new_v = by_no[numbers[0]]
        old_v = by_no.get(numbers[0] - 1)
    else:
        new_v = versions[-1]
        old_v = versions[-2] if len(versions) > 1 else None

    old_files = _revisions.files_at(db, old_v["id"]) if old_v else {}
    new_files = _revisions.files_at(db, new_v["id"])
    old_label = f"v{old_v['version_no']}" if old_v else "∅"
    printed = False
    # A file renamed between the two versions is one document: it is
    # diffed against the text it had under its earlier name.
    from . import docs as _docs

    earlier = {name: _docs.earlier_name(db, manuscript["id"], name,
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
        printed = True
        for line in difflib.unified_diff(
            old_text.splitlines(), new_text.splitlines(),
            fromfile=f"{old_label}/{was}", tofile=f"v{new_v['version_no']}/{name}",
            lineterm="",
        ):
            if line.startswith(("+++", "---")):
                print(ui.bold(line))
            elif line.startswith("@@"):
                print(ui.cyan(line))
            elif line.startswith("+"):
                print(ui.green(line))
            elif line.startswith("-"):
                print(ui.yellow(line))
            else:
                print(line)
    if not printed:
        print(f"No differences between {old_label} and v{new_v['version_no']}"
              + (f" for '{file_filter}'" if file_filter else "") + ".")


def cmd_log(args):
    db = _open_db(args)
    manuscript = _manuscript(db, args)
    rows = db.all(
        "SELECT * FROM editorial_transitions WHERE manuscript_id = ? "
        "ORDER BY created_at DESC LIMIT ?",
        (manuscript["id"], args.limit),
    )
    if not rows:
        print("No transitions recorded yet.")
    for row in reversed(rows):
        print(f"{row['created_at']}  [{row['kind']:>11}] {row['location']}: {row['summary']}")


# --------------------------------------------------- client provenance

# Which tables `provenance <id-prefix>` will look in, and what to call
# the thing it finds. Forensic and deliberately unscoped by manuscript:
# the author has an id and wants to know which chat produced it.
_PROVENANCE_TABLES = (
    ("writeups", "writeup"),
    ("declared_intents", "intent"),
    ("sessions", "session"),
    ("guidance_history", "guidance"),
    ("editorial_reviews", "review"),
    ("editorial_episodes", "episode"),
    ("editorial_transitions", "transition"),
    ("evidence", "evidence"),
    ("concept_nodes", "concept"),
    ("concept_edges", "edge"),
    ("editorial_beliefs", "belief"),
    ("knowledge_proposals", "proposal"),
    ("improvement_tasks", "improvement"),
    ("manuscript_versions", "version"),
)


def _client_name(entry: dict) -> str:
    """`engine/session`, with a `~` when the claim is only ambient."""
    session = entry.get("session") or entry.get("session_id")
    mark = "~" if entry.get("precision") == "ambient" else ""
    return f"{mark}{entry.get('engine') or 'unknown'}/{session or '(unclaimed)'}"


def _client_index(db) -> dict:
    """`(engine, session)` → the rich payload, gathered from every
    session's `metadata.clients`. This is the join §1.1 is built around:
    the ~70-byte key sits on every row, the ~250-byte payload once."""
    index: dict = {}
    try:
        rows = db.all("SELECT id, created_at, metadata FROM sessions "
                      "ORDER BY created_at")
    except Exception:
        return index
    for row in rows:
        for entry in (loads(row["metadata"], {}) or {}).get("clients") or []:
            if not isinstance(entry, dict):
                continue
            key = (entry.get("engine"), entry.get("session"))
            merged = dict(index.get(key) or {})
            merged.update({k: v for k, v in entry.items() if v})
            sessions = list(merged.get("sessions") or [])
            if row["id"] not in sessions:
                sessions.append(row["id"])
            merged["sessions"] = sessions
            index[key] = merged
    return index


def _row_clients(meta: dict) -> list[dict]:
    """Both stamp shapes on one row: the birth key and the touched-by
    list, merged so the renderer has a single thing to print."""
    out: list[dict] = []
    born = meta.get("client")
    if isinstance(born, dict):
        out.append({**born, "born": True})
    for entry in meta.get("clients") or []:
        if not isinstance(entry, dict):
            continue
        existing = next((e for e in out
                         if e.get("engine") == entry.get("engine")
                         and e.get("session") == entry.get("session")), None)
        if existing is not None:
            existing.update({k: v for k, v in entry.items() if v})
        else:
            out.append(dict(entry))
    return out


def _provenance_hits(db, prefix: str) -> list[tuple]:
    hits = []
    for table, label in _PROVENANCE_TABLES:
        try:
            rows = db.all(f"SELECT * FROM {table} WHERE id LIKE ?",
                          (f"%{prefix}%",))
        except Exception:
            continue
        hits.extend((table, label, dict(r)) for r in rows)
    return hits


def _trace_lines(args):
    from . import tracelog

    path = tracelog.log_dir(getattr(args, "workspace", None)) / "trace.jsonl"
    try:
        text = path.read_text(encoding="utf-8")
    except Exception:
        return []
    out = []
    for line in text.splitlines():
        try:
            entry = json.loads(line)
        except Exception:
            continue
        if isinstance(entry, dict):
            out.append(entry)
    return out


def _backfill_note(created_at: str | None) -> None:
    """R5. Old rows carry no stamp, and the verb SAYS so rather than
    rendering them as `unknown` and letting the reader infer a client
    that was never recorded. Nothing is backfilled: correlating old rows
    to old transcripts by timestamp is a confident guess across parallel
    chats, which is the one failure this whole mechanism exists to
    prevent."""
    if created_at and created_at >= clients.STAMPING_SINCE:
        return
    print()
    print(f"note  rows created before {clients.STAMPING_SINCE} carry no "
          f"client stamp; for those,")
    print("      attribution is by timestamp correlation only. The method "
          "that still works:")
    print("      grep the chat transcripts for the id — the filename is "
          "the session.")
    print("      grep -l '<id>' ~/.claude/projects/<cwd-with-dashes>/*.jsonl")


def _print_client_body(entry: dict, rich: dict, indent: str = "      ") -> None:
    label = rich.get("label") or entry.get("label")
    if label:
        print(f"{indent}{label}")
    verbs = entry.get("verbs") or []
    if verbs:
        print(f"{indent}{', '.join(str(v) for v in verbs)}")
    note = entry.get("note") or rich.get("note")
    if note:
        print(f"{indent}{note}")
    hint = rich.get("transcript_hint") or entry.get("transcript_hint")
    if hint:
        print(f"{indent}transcript {hint}")


def _client_listing(db, index: dict) -> dict:
    """Every chat we have seen. The rich payload only exists for chats
    that opened an AuthorLM session — a conversational surface does, bare
    CLI use does not — so this also sweeps the row stamps, or a CLI-only
    workspace would report no clients while every row named one."""
    listing = {k: dict(v) for k, v in index.items()}
    for table, _label in _PROVENANCE_TABLES:
        try:
            rows = db.all(f"SELECT created_at, metadata FROM {table}")
        except Exception:
            continue
        for row in rows:
            for entry in _row_clients(loads(row["metadata"], {}) or {}):
                key = (entry.get("engine"), entry.get("session"))
                known = listing.setdefault(key, {
                    "engine": key[0], "session": key[1],
                    "precision": entry.get("precision")})
                seen = entry.get("last") or row["created_at"]
                if seen and seen > (known.get("last_seen") or ""):
                    known["last_seen"] = seen
                first = entry.get("first") or row["created_at"]
                if first and first < (known.get("first_seen") or first):
                    known["first_seen"] = first
                known.setdefault("first_seen", first)
    return listing


def _print_clients_listing(listing: dict) -> None:
    if not listing:
        print("No clients recorded yet. Rows carry a client stamp only from "
              f"{clients.STAMPING_SINCE}.")
        return
    ordered = sorted(listing.values(),
                     key=lambda e: e.get("last_seen") or "", reverse=True)
    for entry in ordered:
        span = (f"{entry.get('first_seen', '?')} → {entry.get('last_seen', '?')}"
                if entry.get("first_seen") else "")
        print(f"{_client_name(entry):<44} {entry.get('precision', '?'):<8} {span}")
        _print_client_body(entry, entry, indent="    ")


def _print_beats(db, writeup: dict, index: dict) -> None:
    rows = db.all(
        "SELECT * FROM guidance_history WHERE batch_id = ? "
        "ORDER BY batch_index", (writeup["id"],))
    if not rows:
        return
    print()
    print("beats")
    crossed = False
    for row in rows:
        meta = loads(row["metadata"], {}) or {}
        proposed = meta.get("client") if isinstance(meta.get("client"), dict) else None
        accepted = meta.get("accepted_by") if isinstance(
            meta.get("accepted_by"), dict) else None
        if accepted is None:
            review = db.one(
                "SELECT metadata FROM editorial_reviews WHERE guidance_id = ? "
                "ORDER BY created_at DESC LIMIT 1", (row["id"],))
            if review is not None:
                candidate = (loads(review["metadata"], {}) or {}).get("client")
                if isinstance(candidate, dict):
                    accepted = candidate
        line = (f"  n{row['batch_index']}  {row['id'][:8]}  "
                f"proposed by {_client_name(proposed) if proposed else '(unstamped)'}")
        if accepted:
            line += f"   {row['state']} by {_client_name(accepted)}"
            if proposed and (accepted.get("engine"), accepted.get("session")) != (
                    proposed.get("engine"), proposed.get("session")):
                line += "  ←"
                crossed = True
        print(line)
    if crossed:
        print()
        print("  ← a beat drafted by one chat and settled by another")


def cmd_version_store(args):
    """`version-store convert` moves a workspace made before the version
    store from whole-manuscript JSON per version to one copy of each file
    text (revisions.py). It first copies the database beside its backups
    as `pre-version-store-<time>.db`, the way back; converts and checks in
    one transaction; then, with `--vacuum`, gives the freed space back to
    the disk. `version-store check` reads every version back and checks
    it against its checksum. Neither changes a version id, number or
    checksum."""
    import sqlite3
    from datetime import datetime, timezone

    from . import backup

    db = _open_db(args)
    if args.action == "check":
        report = _revisions.check_store(db)
        print(f"{report['versions']} versions, {report['file_copies']} "
              f"files, {report['texts']} distinct texts "
              f"({report['unheld_texts']} held by no version).")
        for key, label in (("bad_texts", "texts whose hash is wrong"),
                           ("missing_texts", "versions missing a text"),
                           ("checksum_mismatches",
                            "versions not matching their checksum")):
            if report[key]:
                print(ui.red(f"{len(report[key])} {label}: "
                             + ", ".join(report[key][:10])))
        if not report["ok"]:
            sys.exit(1)
        print("Every version reads back whole and matches its checksum.")
        return

    size_before = db.path.stat().st_size
    if _revisions.store_converted(db):
        print("Version history is already in the version store.")
    else:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
        folder = backup.backup_dir(db.path)
        folder.mkdir(parents=True, exist_ok=True)
        keep = folder / f"pre-version-store-{stamp}.db"
        db.conn.commit()
        target = sqlite3.connect(str(keep))
        try:
            db.conn.backup(target)
        finally:
            target.close()
        print(f"Copied the database to {keep} (the way back).")

        def progress(stage, done, total):
            if done == total or done % 200 == 0:
                print(ui.dim(f"  {stage}: {done}/{total}"), flush=True)

        report = _revisions.convert_store(db, progress=progress)
        print(f"Converted {report['versions']} versions: "
              f"{report['file_copies']} file copies "
              f"({report['raw_bytes'] / 1e6:.1f} MB) now name "
              f"{report['texts_added']} distinct texts. Every version read "
              "back identical to its old JSON.")
        if report["checksum_mismatches"]:
            print(ui.yellow(
                f"{len(report['checksum_mismatches'])} version(s) did not "
                "match their checksum before conversion and still do not "
                "(kept as recorded): "
                + ", ".join(report["checksum_mismatches"][:10])))
    if args.vacuum:
        db.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        db.conn.execute("VACUUM")
        db.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    print(f"Database: {size_before / 1e6:.1f} MB before, "
          f"{db.path.stat().st_size / 1e6:.1f} MB now"
          + ("" if args.vacuum else
             " (the freed pages are reused; --vacuum gives them back "
             "to the disk)") + ".")


def cmd_dbperf(args):
    """Read the always-on database performance log. Read-only, no
    network, no LLM, no writes — and it does not open the database, so it
    is safe against a live workspace mid-flight."""
    from . import dbperf

    for line in dbperf.report(dbperf.log_dir(getattr(args, "workspace", None)),
                              days=args.days, top=args.top):
        print(line)


def cmd_usage(args):
    """Read the always-on usage ledger. Read-only, no network, no LLM, no
    writes — and it does not open the database, so it is safe against a
    live workspace mid-flight.

    `--sweep` is the ONE exception and is explicit: the plain reader never
    sweeps, because a report that silently changes what it is reporting on
    is not a report, and an implicit sweep would put a transcript parse on
    a read-only verb."""
    from . import usage

    workspace = getattr(args, "workspace", None)
    if args.sweep:
        swept = usage.sweep_all(workspace, force=True)
        print(f"swept {len(swept)} live chat session(s)")
        print()
    directory = usage.log_dir(workspace)
    if getattr(args, "json", False):
        print(json.dumps(usage.read_entries(directory), indent=1))
        return
    for line in usage.report(directory, days=args.days, top=args.top,
                             by=args.by, workspace=workspace):
        print(line)


def cmd_provenance(args):
    """Which chat did this. Read-only, no network, no LLM, no writes —
    safe to run against a live workspace mid-flight."""
    db = _open_db(args)
    index = _client_index(db)

    if args.clients or (not args.id and not args.client):
        _print_clients_listing(_client_listing(db, index))
        return

    if args.client:
        matches = [e for k, e in _client_listing(db, index).items()
                   if k[1] and args.client in str(k[1])]
        if not matches:
            print(f"No client matching '{args.client}'. "
                  f"Try `authorlm provenance --clients`.")
            return
        for entry in matches:
            print(f"{_client_name(entry)}   {entry.get('label') or ''}".rstrip())
            print(f"  {entry.get('first_seen', '?')} → {entry.get('last_seen', '?')}")
            if entry.get("transcript_hint"):
                print(f"  transcript {entry['transcript_hint']}")
            print(f"  sessions   {' '.join(entry.get('sessions') or []) or '-'}")
            target = (entry.get("engine"), entry.get("session"))
            for table, label in _PROVENANCE_TABLES:
                if table == "sessions":
                    continue
                try:
                    rows = db.all(f"SELECT id, metadata FROM {table}")
                except Exception:
                    continue
                ids = [r["id"] for r in rows
                       if any((c.get("engine"), c.get("session")) == target
                              for c in _row_clients(loads(r["metadata"], {}) or {}))]
                if not ids:
                    continue
                shown = " ".join(i[:8] for i in ids[:6])
                more = f" (+{len(ids) - 6})" if len(ids) > 6 else ""
                print(f"  {label:<10} {shown}{more}")
            traced = [t for t in _trace_lines(args)
                      if isinstance(t.get("client"), dict)
                      and t["client"].get("session") == entry.get("session")]
            if traced:
                errors = sum(1 for t in traced if not t.get("ok", True))
                print(f"  verbs      {len(traced)} invocations, {errors} errors"
                      f"    (trace.jsonl)")
            print()
        return

    hits = _provenance_hits(db, args.id)
    if not hits:
        sys.exit(f"error: no object matching '{args.id}'.")
    if len({h[2]["id"] for h in hits}) > 1:
        names = ", ".join(sorted(h[2]["id"] for h in hits)[:6])
        sys.exit(f"error: '{args.id}' is ambiguous ({len(hits)} objects): {names}")
    table, label, row = hits[0]

    print(f"{row['id']}  {label}  created {row['created_at']}")
    meta = loads(row.get("metadata"), {}) or {}
    entries = _row_clients(meta)
    print()
    if not entries:
        print(f"No client stamp on this {label}.")
    else:
        print(f"clients that touched this {label}")
        for entry in entries:
            rich = index.get((entry.get("engine"), entry.get("session")), {})
            span = ""
            if entry.get("first") or entry.get("last"):
                span = f"{entry.get('first', '?')} → {entry.get('last', '?')}"
            elif entry.get("born"):
                span = "created it"
            print(f"  {_client_name(entry):<44} "
                  f"{entry.get('precision', '?'):<8} {span}".rstrip())
            _print_client_body(entry, rich)
    if table == "writeups":
        _print_beats(db, row, index)
    _backfill_note(row.get("created_at"))


def cmd_client_hook(args):
    """Hidden. The `SessionStart` / `SessionEnd` hook target: reads the
    engine's documented JSON payload on stdin and writes (or removes) one
    per-session marker file.

    Exits 0 always and prints NOTHING to stdout — a SessionStart hook's
    stdout is injected into the model's context and we have nothing to
    say to it. Every failure is swallowed: a provenance hook must never
    be the reason a chat fails to start."""
    from .adapters import claude_code

    if args.print_setup:
        print(claude_code.setup_snippet())
        print()
        print("# Paste into .claude/settings.json in this repo (committable, "
              "binds every")
        print("# chat started here) or ~/.claude/settings.json (all "
              "projects, personal).")
        print("# The hook only ENRICHES: a chat without it is still "
              "attributed exactly.")
        return
    try:
        raw = sys.stdin.read()
    except Exception:
        return
    try:
        payload = json.loads(raw) if raw.strip() else {}
    except Exception:
        return
    if not isinstance(payload, dict):
        return
    try:
        workspace = getattr(args, "workspace", None)
        if args.end:
            # One forced sweep BEFORE the unlink. This is the only place a
            # chat's TAIL — everything after its last AuthorLM verb — is
            # ever counted, and the tail of a long session is often its
            # largest part. `allow_recompute=False`: the discontinuity path
            # is a full file read and the hook's documented shared
            # SessionEnd budget is 1.5 s, so this sweep declines that work
            # and takes the `restart` loss. Nothing is lost permanently —
            # the checkpoint is left untouched, so the next opportunistic
            # sweep of this session (a resume) still sees the
            # discontinuity and does the recompute off the hook's clock.
            from . import clients as _clients, usage as _usage

            _usage.sweep_session(
                _clients.Client(engine=claude_code.ENGINE,
                                session_id=payload.get("session_id"),
                                transcript_hint=payload.get("transcript_path"),
                                precision="exact", adapter="claude-code"),
                workspace=workspace, force=True, allow_recompute=False,
                final=True)
            _usage.flush("client-hook session-end")
            claude_code.clear_marker(payload.get("session_id"),
                                     workspace=workspace)
        else:
            claude_code.write_marker(payload, os.environ, workspace=workspace)
    except Exception:
        pass


def cmd_history(args):
    db = _open_db(args)
    manuscript = _manuscript(db, args)
    action = args.action or "list"

    if action == "list":
        counts = _revisions.file_counts(db, manuscript["id"])
        for row in _revisions.list_versions(db, manuscript["id"]):
            print(
                f"v{row['version_no']}  {row['created_at']}  {row['checksum'][:12]}  "
                f"{counts.get(row['id'], 0)} file(s)  session={row['session_id'] or '-'}"
            )
        return

    if action == "file":
        # The same read an engine's essay_version request gets
        # (engines/catalogue.py), so the owner sees what the model saw.
        if not args.version or not args.as_of:
            sys.exit("error: 'history file' needs a file and a date. "
                     "authorlm history file <file.md> --as-of 2026-10-10")
        from .engines import catalogue as cat

        reader = cat.BookReader(args.workspace, manuscript["name"],
                                refresh=False, _db=db, _manuscript=manuscript)
        request = {"file": args.version, "as_of": args.as_of}
        if args.section is not None:
            request["section"] = args.section
        text, entry = cat.run(reader, "essay_version", request)
        if entry["declined"]:
            sys.exit(f"error: {entry['declined']}.")
        print(text)
        return

    if not args.version:
        sys.exit(f"error: 'history {action}' needs a version number, e.g. 'history {action} 3'.")
    number = int(args.version.lstrip("v"))

    if action == "show":
        try:
            version = api.get_version(db, manuscript, number)
        except LookupError as err:
            sys.exit(f"error: {err}")
        for name, text in sorted(_revisions.files_at(db, version["id"]).items()):
            print(ui.dim(f"--- {name} ---"))
            print(text)
        return

    # restore
    try:
        report = api.restore_version(db, manuscript, number, _load_config(args))
    except LookupError as err:
        sys.exit(f"error: {err}")
    print(f"Restored v{number}'s content to disk and collected it as v{report['version_no']} "
          "— history advances, it is never rewound.")
    print(f"Detected {len(report['transitions'])} editorial transition(s) versus the prior revision.")


def cmd_triage_app(args):
    from .triage_server import run

    run(args.workspace, getattr(args, "manuscript", None), host=args.host,
        port=args.port, open_browser=not args.no_open)


def cmd_workbench(args):
    from .workbench_server import run

    run(args.workspace, getattr(args, "manuscript", None), host=args.host,
        port=args.port, open_browser=not args.no_open)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="authorlm",
        description="AuthorLM — an editorial collaborator that learns your writing practice.",
    )
    parser.add_argument(
        "-w", "--workspace", default=None,
        help="directory holding AuthorLM's data — the .authorlm/ folder with "
             "the database. Defaults to AUTHORLM_WORKSPACE from the "
             "checkout's .env ('authorlm setup' writes it), else your home "
             "directory. A missing database is an error, not an invitation: "
             "only 'init' with -w, or 'setup', creates one")
    parser.add_argument("-m", "--manuscript", help="manuscript name (needed only if several exist)")
    # Accept --workspace/--manuscript after the subcommand too (e.g.
    # 'session start -m X'). SUPPRESS keeps the subparser from
    # clobbering a value given before the subcommand.
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("-w", "--workspace", default=argparse.SUPPRESS,
                        help="workspace override (default: AUTHORLM_WORKSPACE from .env, else ~)")
    common.add_argument("-m", "--manuscript", default=argparse.SUPPRESS,
                        help="manuscript name (needed only if several exist)")
    sub = parser.add_subparsers(dest="command", required=True)
    original_add_parser = sub.add_parser

    from .prompt_registry import HELP_NOTE

    def add_parser(name, *a, **kw):
        kw.setdefault("parents", [common])
        if name in LLM_VERBS:
            desc = kw.get("description") or kw.get("help") or ""
            kw["description"] = (desc + "\n\n" + HELP_NOTE).strip()
            kw.setdefault("formatter_class", argparse.RawDescriptionHelpFormatter)
        return original_add_parser(name, *a, **kw)

    sub.add_parser = add_parser

    p = sub.add_parser(
        "setup", help="point this checkout at a workspace and create its database")
    p.add_argument("--no-questions", action="store_true", dest="no_questions",
                   help="create the database without asking (with --workspace)")
    p.set_defaults(func=cmd_setup)

    p = sub.add_parser("init", help="register a manuscript directory")
    p.add_argument("--name", required=True)
    p.add_argument("--path", required=True)
    p.add_argument("--author", default="",
                   help="author or pen name used for publication")
    p.add_argument("--copyright-owner", default="",
                   help="legal or organizational copyright owner")
    p.add_argument("--paperback-isbn", default="",
                   help="ISBN-13 assigned to the paperback edition")
    p.add_argument("--hardcover-isbn", default="",
                   help="ISBN-13 assigned to the hardcover edition")
    p.add_argument("--extraction", default=None, choices=["on", "off"],
                   help="off registers the manuscript with concept "
                        "extraction switched off for good, not just at "
                        "init (a machine-kept manuscript); change it "
                        "later with 'manuscript set --extraction'")
    p.set_defaults(func=cmd_init)

    p = sub.add_parser(
        "manuscript", help="show or set manuscript publication metadata")
    p.add_argument("action", choices=["show", "set"])
    p.add_argument("--json", action="store_true",
                   help="show: the identity, title and subtitle as one JSON line")
    p.add_argument("--author", default=None,
                   help="author or pen name used for publication")
    p.add_argument("--copyright-owner", default=None,
                   help="legal or organizational copyright owner")
    p.add_argument("--paperback-isbn", default=None,
                   help="ISBN-13 assigned to the paperback edition")
    p.add_argument("--hardcover-isbn", default=None,
                   help="ISBN-13 assigned to the hardcover edition")
    p.add_argument("--trim-size", default=None, metavar="WxH",
                   help="print trim size in inches, e.g. 6x9 (the book "
                        "profile refuses to build without one)")
    p.add_argument("--narrator", default=None,
                   help="the audiobook's narrator, for the credits and tags")
    p.add_argument("--publisher", default=None,
                   help="the publisher named in the closing credits")
    p.add_argument("--copyright-year", default=None, metavar="YYYY",
                   help="four-digit copyright year (empty clears)")
    p.add_argument("--language", default=None, metavar="CODE",
                   help="publication language, e.g. en or en-US")
    p.add_argument("--bleed", default=None, choices=["yes", "no"],
                   help="whether the print interior bleeds to the page "
                        "edge (adds 0.125in to the page on three sides)")
    p.add_argument("--extraction", default=None, choices=["on", "off"],
                   help="concept extraction for this manuscript alone; "
                        "the global [extraction] enabled switch still "
                        "wins when it is off")
    p.add_argument("--document-ids", default=None, choices=["on", "off"],
                   dest="document_ids",
                   help="stable ids for this manuscript's chapters, so a "
                        "renamed chapter keeps its records; on backs up "
                        "the database first, then gives every file its id "
                        "(on for a new manuscript, off for one that "
                        "existed before the setting)")
    p.add_argument("--agent-edits", default=None,
                   choices=["forms", "direct"], dest="agent_edits",
                   help="how an agent's edit reaches a chapter in the book "
                        "workflow: forms (the default: it waits for the "
                        "author) or direct (a step that changes text lands "
                        "its changes in the file, each recorded in a change "
                        "list the author reads and can put back)")
    p.set_defaults(func=cmd_manuscript)

    p = sub.add_parser("unregister", help="remove a manuscript and ALL its data (clean slate)")
    p.add_argument("name", nargs="?", help="manuscript name to remove (or use -m)")
    p.set_defaults(func=cmd_unregister)

    p = sub.add_parser("session", help="start/end an authoring session")
    p.add_argument("action", choices=["start", "end"])
    p.set_defaults(func=cmd_session)

    p = sub.add_parser("briefing", help="show the learning briefing")
    p.set_defaults(func=cmd_briefing)

    p = sub.add_parser(
        "triage-app",
        help="open the interactive Concept and Edge Triage App",
        description="Open a local, schema-driven grid for concept and edge "
                    "analysis and triage. Analysis runs only when requested.")
    p.add_argument("--host", default="127.0.0.1",
                   help="local interface to bind (default: 127.0.0.1)")
    p.add_argument("--port", type=int, default=0,
                   help="local port (default: choose a free port)")
    p.add_argument("--no-open", action="store_true",
                   help="print the URL without opening a browser")
    p.set_defaults(func=cmd_triage_app)

    p = sub.add_parser(
        "workbench",
        help="open the pronunciation workbench (audiobook)",
        description="Serve the pronunciation workbench on a local port and "
                    "open it: every word in pronunciations.md, every voice "
                    "that says it, Regenerate and listen, Save, Push, Export. "
                    "Nothing spends credits until Regenerate is pressed.")
    p.add_argument("--host", default="127.0.0.1",
                   help="local interface to bind (default: 127.0.0.1)")
    p.add_argument("--port", type=int, default=0,
                   help="local port (default: choose a free port)")
    p.add_argument("--no-open", action="store_true",
                   help="print the URL without opening a browser")
    p.set_defaults(func=cmd_workbench)

    p = sub.add_parser("intent", help="declare/scope/complete/abandon/list "
                                      "writing intents")
    p.add_argument("action", choices=["declare", "show", "scope", "complete",
                                      "abandon", "retire", "list"])
    p.add_argument("statement", nargs="?",
                   help="intent statement (declare) or id prefix "
                        "(show/scope/complete/abandon)")
    p.add_argument("--outcome", help="outcome note (complete) or reason (abandon)")
    p.add_argument("--scope", metavar="FILE",
                   help="declare/scope: the goal applies to this essay only")
    p.add_argument("--chapter", metavar="OPENER",
                   help="declare/scope: the goal applies to every essay "
                        "beneath this toc opener")
    # NOT `--manuscript`: `-m/--manuscript` is already on every subparser
    # (the `common` parent, above), and a second registration is an
    # argparse conflict at parser-build time. `--book-wide` says the same
    # thing and cannot be mistaken for the manuscript SELECTOR.
    p.add_argument("--book-wide", dest="manuscript_wide",
                   action="store_true",
                   help="declare/scope: the goal applies to the whole book "
                        "(what an absent scope already means)")
    p.add_argument("--triage", action="store_true",
                   help="scope: the one-time sitting — every unscoped active "
                        "intent with the files its episodes actually touched")
    p.set_defaults(func=cmd_intent)

    p = sub.add_parser(
        "critique",
        help="external critique: import a report as proposed items, triage "
             "them, then the essay-by-essay edit pass — run → triage "
             "--edits → write → (read in Docs) → resolve; "
             "'list --decided' reads the past verdicts back "
             "(docs/critique-pass-design.md)")
    p.add_argument("action",
                   choices=["import", "status", "list", "triage",
                            "show", "reason", "reopen",
                            "run", "edits", "write", "resolve", "rollback"])
    p.add_argument("target", nargs="?",
                   help="import: manifest JSON | show/reason/reopen: item id "
                        "prefix | run/edits/write/resolve/rollback: essay file")
    p.add_argument("--edits", metavar="ESSAY",
                   help="triage: verdicts on the STAGED EDITS of this essay "
                        "(k/r/e/u/s/x) instead of critique items")
    p.add_argument("--undo", nargs="+", metavar="N|ID",
                   help="triage --edits: send edits back to proposed")
    p.add_argument("--force", action="store_true",
                   help="run: proceed past the preflight gate WITHOUT the "
                        "unconfirmed items (never with them)")
    p.add_argument("--query",
                   help="show / list --decided: search critique items by "
                        "text (statement, reason, or the critic's original)")
    p.add_argument("--decided", action="store_true",
                   help="list: the resolved items instead of the pending "
                        "queue — every past verdict with its reason "
                        "(narrow with --scope/--verdict/--query)")
    p.add_argument("--verdict",
                   choices=["accept", "reject", "revise", "retired"],
                   help="list --decided: only items answered this way "
                        "('retired' = accepted once, retired since)")
    p.add_argument("--scope",
                   help="list/triage: only intents scoped to this file; "
                        "'manuscript' = only manuscript-wide items (the "
                        "global sitting)")
    p.add_argument("--accept", nargs="+", metavar="N|ID",
                   help="triage: accept items by 'critique list' number or "
                        "id prefix (non-interactive)")
    p.add_argument("--reject", nargs="+", metavar="N|ID",
                   help="triage: reject items by list number or id prefix "
                        "(requires --reason)")
    p.add_argument("--reason", help="triage: the author's verbatim reason for --reject")
    p.add_argument("--revise", metavar="N|ID",
                   help="triage: accept one item with the author's own "
                        "wording (requires --text; provenance flips to author)")
    p.add_argument("--text", help="triage: replacement wording for --revise")
    p.set_defaults(func=cmd_critique)

    p = sub.add_parser(
        "summarize",
        help="the summary hierarchy — paragraph records, section summaries "
             "and the essay summaries that are the editor's working memory "
             "of the whole book (docs/summary-hierarchy-design.md)")
    p.add_argument("action",
                   choices=["status", "show", "rebuild", "outline", "put"])
    p.add_argument("file", nargs="?",
                   help="show/outline: the unit; rebuild: one unit only "
                        "(against current prior summaries; downstream "
                        "marked stale)")
    p.add_argument("--level", choices=["paragraph", "section", "essay"],
                   help="status: that level's row counts per unit; rebuild: "
                        "bring this level up to date, lower levels first "
                        "(default essay)")
    p.add_argument("--all", action="store_true",
                   help="rebuild: every row of the level from scratch "
                        "(default rebuilds only missing, stale and "
                        "upstream-stale rows)")
    p.add_argument("--section", type=int, metavar="N",
                   help="show: section N's summary and its paragraph gists; "
                        "put: the section whose summary is read from stdin")
    p.add_argument("--paragraph", type=int, metavar="N",
                   help="show: paragraph N's record")
    p.add_argument("--json", action="store_true",
                   help="show: machine-readable output")
    p.add_argument("--model",
                   help="rebuild: the model for every level this run builds, "
                        "in place of [summaries]/[critique] (e.g. "
                        "anthropic/claude-opus-5)")
    p.add_argument("--effort", choices=["low", "medium", "high"],
                   help="rebuild: the reasoning effort sent with each call, "
                        "where the model's profile accepts one")
    p.set_defaults(func=cmd_summarize)

    p = sub.add_parser(
        "devedit",
        help="a whole-book developmental edit run: coverage, steps, the term "
             "index, agent context packs, letter decisions and the review "
             "queue (the developmental-editing skill drives it)")
    p.add_argument("action",
                   choices=["new", "coverage", "status", "step", "terms",
                            "pack", "decisions", "decide", "gather", "group",
                            "build-queue", "next", "verdict", "models",
                            "read", "note", "stage", "audit", "arc",
                            "import-record"])
    p.add_argument("params", nargs="*",
                   help="step: <step> <status>; pack: <file>; read: <file>; "
                        "decide: <n> "
                        "<answer>; verdict: <id> accept|reject|defer; arc: "
                        "status | pack <file> | show <file> | propose <file> "
                        "(round JSON on stdin) | answer <file> (--text or stdin) "
                        "| settle <file> arc <n>|keep|none (arc JSON on stdin "
                        "when no <n>; none needs --reason)")
    p.add_argument("--run", help="the run id (default: the latest)")
    p.add_argument("--lock", action="store_true",
                   help="coverage: lock the proposed coverage, so the steps "
                        "can run")
    p.add_argument("--edit", action="append", metavar="FILE",
                   help="coverage: edit this covered file (e.g. a Preface the "
                        "TOC files as front matter); repeatable")
    p.add_argument("--reference", action="append", metavar="FILE",
                   help="coverage: read this covered file only as reference; "
                        "repeatable")
    p.add_argument("--book", action="store_true",
                   help="pack: the cross-book pack instead of one essay's")
    p.add_argument("--stage", type=int,
                   help="pack --book, decisions, decide: this stage (default "
                        "the current one)")
    p.add_argument("--trial", action="store_true",
                   help="pack: one essay out of order, for a trial pass")
    p.add_argument("--section", type=int,
                   help="read: only this section, by its ordinal")
    p.add_argument("--via", action="append", metavar="FILE",
                   help="read: the source that names the file (repeat for a "
                        "chain: the first a core source, each naming the next)")
    p.add_argument("--executor", choices=["authorlm", "session"],
                   help="step: who ran it")
    p.add_argument("--model", help="step: the model the run reported")
    p.add_argument("--effort", choices=["low", "medium", "high"],
                   help="step: the reasoning effort used")
    p.add_argument("--note", help="step: a short note")
    p.add_argument("--reason", help="decide/verdict: the author's reason")
    p.add_argument("--provisional", action="store_true",
                   help="decide: record the answer as provisional")
    p.add_argument("--text", help="verdict accept: the author's own wording; "
                                  "note: the notebook entry")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.set_defaults(func=cmd_devedit)

    from .workflow import cli as _workflow_cli
    _workflow_cli.add_parser(sub, common)
    # The engines fill the workflow's registry (workflow/contract.py) on
    # import; the workflow never imports them itself.
    from . import engines as _engines  # noqa: F401

    _add_register_parser(sub, common)
    _add_book_parser(sub, common)
    _add_engine_parser(sub, common)

    p = sub.add_parser(
        "prompts",
        help="every LLM prompt AuthorLM sends, and where to read/edit each "
             "(file prompts under authorlm/prompts/, inline ones in modules)")
    p.add_argument("action", nargs="?", default="list", choices=["list", "show"])
    p.add_argument("name", nargs="?", help="show: prompt name from the list")
    p.set_defaults(func=cmd_prompts)

    p = sub.add_parser("concept", help="manage the Concept Graph")
    p.add_argument("action",
                   choices=["add", "link", "list", "show", "confirm", "unconfirm",
                            "reject-edge", "reject", "retire", "revive",
                            "triage", "edit",
                            "alias", "merge"])
    p.add_argument("params", nargs="*",
                   help="add/show/confirm/unconfirm/reject-edge/edit: name or edge id; "
                        "link: <from> <relation> <to>; retire: one or more names; "
                        "alias: <name> <alias>…; merge: <canonical> <duplicate>")
    p.add_argument("--kind", default=None,
                   choices=sorted(cg.NODE_KINDS),
                   help="node kind — used by add, and by confirm to retype")
    p.add_argument("--notes", help="free-text notes stored on the concept")
    p.add_argument("--all", action="store_true",
                   help="list: include retired/rejected; confirm: all unconfirmed")
    p.add_argument("--all-kind", metavar="KIND", choices=sorted(cg.NODE_KINDS),
                   help="confirm/retire every unconfirmed extracted concept of this kind")
    p.add_argument("--nodes", action="store_true", help="triage: concepts only")
    p.add_argument("--edges", action="store_true", help="triage: relationships only")
    p.add_argument("--deterministic", action="store_true",
                   help="triage: " + triage_service.DETERMINISTIC_TRIAGE_HELP)
    p.add_argument("--apply", action="store_true",
                   help="triage --deterministic: apply every reported decision")
    p.add_argument("--remove", nargs="+", metavar="ALIAS",
                   help="alias: withdraw these aliases instead of adding")
    p.set_defaults(func=cmd_concept)

    p = sub.add_parser("collect", help="snapshot the manuscript and detect transitions")
    p.add_argument("--auto", action="store_true", help=argparse.SUPPRESS)
    p.set_defaults(func=cmd_collect)

    p = sub.add_parser(
        "write",
        help="beat-by-beat co-writing loop: draft → author verdict → append "
             "(docs/autoregressive-writing-design.md); 'write start' is the "
             "construction step of 'authorlm workflow'; it runs the old "
             "machinery, outside the workflow even at that step, so it "
             "always needs --skip-reason")
    p.add_argument("action",
                   choices=["start", "plan", "intents", "status", "draft",
                            "critique", "propose", "show", "landed", "accept",
                            "reject", "learn", "complete", "abandon",
                            "digest"])
    p.add_argument("params", nargs="*", help="start: <file>")
    p.add_argument("--intent", action="append", metavar="ID",
                   help="start: reach for these intents BY NAME, skipping "
                        "derivation (repeatable; the first is the primary). "
                        "Without it the set is derived from the scopes "
                        "covering the essay")
    p.add_argument("--add", action="append", metavar="ID",
                   help="intents: join this intent to the writeup")
    p.add_argument("--remove", dest="remove_intent", action="append",
                   metavar="ID",
                   help="intents: drop it (only while the set is proposed)")
    p.add_argument("--primary", metavar="ID",
                   help="intents: the member whose episode carries this "
                        "writeup's transitions and verdicts")
    p.add_argument("--defer", metavar="ID",
                   help="intents: a ratified member this writeup will not "
                        "serve (--reason required)")
    p.add_argument("--ignore", action="append", metavar="ID",
                   help="intents: dismiss a newly-in-scope intent so the "
                        "flag stops recurring")
    p.add_argument("--new", action="store_true",
                   help="start: create <file>; it does not exist yet "
                        "(requires --after and --style; the one-paragraph "
                        "brief travels on stdin)")
    p.add_argument("--style", metavar="GUIDE",
                   help="start --new: the style guide to attach to the new "
                        "file (style attach cannot run before the file exists)")
    p.add_argument("--dispositions", action="store_true",
                   help="digest: merge point dispositions (JSON on stdin)")
    p.add_argument("--show", action="store_true",
                   help="digest: print the stored digest and the accounting "
                        "tally")
    p.add_argument("--after",
                   help="start: placement for an essay with no toc entry "
                        "yet — the file it follows, or 'start' to open the "
                        "book. Without it the reading order's own position "
                        "is used (unlisted files sort to the end)")
    p.add_argument("--writeup", help="which writeup: an id prefix or the "
                                     "essay's file name (default: the active "
                                     "writeup, when there is only one)")
    p.add_argument("--why", help="propose: which concepts the draft realizes, "
                                 "which precedent it follows (required)")
    p.add_argument("--reason", help="reject: the author's why, verbatim "
                                    "(required); intents --defer: required; "
                                    "accept: optional")
    p.add_argument("--replace", action="store_true",
                   help="plan: replace the remaining (unwritten) beats; "
                        "digest: replace the stored digest")
    p.add_argument("--dry-run", action="store_true", dest="dry_run",
                   help="draft: assemble and print the payload with a "
                        "sha256 per block, and make NO model call — the way "
                        "to audit what is sent and to find a silent cache "
                        "invalidator between two beats")
    p.add_argument("--out", metavar="PATH",
                   help="draft --dry-run / critique: write the payload to "
                        "this file (for a clean-context drafter or critic) "
                        "and print only its sizes and hashes")
    p.add_argument("--critique", metavar="PATH",
                   help="propose: the critic's report for this exact draft "
                        "(VERDICT PASS required)")
    p.add_argument("--no-critic", metavar="REASON", dest="no_critic",
                   help="propose: skip the critic gate with a reason that is "
                        "recorded (e.g. the author dictated the text)")
    p.add_argument("--plain", action="store_true",
                   help="show: the pending draft as registered, without the "
                        "change marks")
    p.add_argument("--changed", action="store_true",
                   help="show: only the paragraphs that changed against the "
                        "original, with a count of the ones left out")
    p.add_argument("--html", action="store_true",
                   help="show: the marked view as an HTML fragment "
                        "(<span class=\"chg\"> on changed spans) for a "
                        "colored rendering")
    p.add_argument("--lint-override", metavar="REASON", dest="lint_override",
                   help="propose: register despite lint ERRORs, with a reason "
                        "that is recorded (a refrain, a quotation)")
    p.add_argument("--skip-reason", dest="skip_reason", metavar="SENTENCE",
                   help="start: run it outside the essay's workflow; one "
                        "sentence of why, recorded on the workflow as a skip")
    p.set_defaults(func=cmd_write)

    p = sub.add_parser("diff", help="colored diff between collected versions "
                                    "(default: the last two)")
    p.add_argument("params", nargs="*",
                   help="versions and/or a file filter, e.g.: diff · diff v4 · "
                        "diff v3 v5 · diff v5 sermons")
    p.set_defaults(func=cmd_diff)

    p = sub.add_parser(
        "doc", help="manage chapter files: list, add, rename, retire, "
                    "revive, "
                    "push/pull (Google Docs), diff/merge against the pushed "
                    "base, resolve-comments, create-manuscript, auth",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="examples:\n"
               "  doc rename becker.md denial.md   rename a chapter; its "
               "summaries, style, intents, Doc tab, audio and review "
               "records follow it (--dry-run shows what would move)\n"
               "  doc push becker.md          push one file's tab\n"
               "  doc pull                    pull every tab\n"
               "  doc bind <doc-id-or-url>    adopt an existing master Doc "
               "(fresh workspace); then doc pull fills the folder\n"
               "  doc add guest.md --stdin < guest.md   a new chapter with "
               "its text\n"
               "  doc read becker.md          the tab as it stands in the "
               "Doc, as JSON (writes nothing); --at 12: the text at v12\n"
               "  doc diff becker.md          base→Doc and base→local diffs "
               "and the three-way state (writes nothing)\n"
               "  doc merge becker.md         three-way merge into "
               "_drafts/becker.merged.md (never pushes)\n"
               "  doc resolve-comments AAAB AAAC   resolve addressed "
               "comments with a receipt\n"
               "  doc access <doc-id-or-url>  who can open a review copy, "
               "and whether it is confidential\n"
               "  doc share <doc-id-or-url> --commenter reader@example.com  "
               "comment access for one reader; link sharing and "
               "download/print/copy off")
    p.add_argument("action", choices=["list", "add", "rename", "retire",
                                      "revive",
                                      "show", "push", "pull", "open", "auth",
                                      "bind", "create-manuscript", "threads",
                                      "propose", "decide", "diff", "merge",
                                      "resolve-comments", "share",
                                      "access", "read"])
    p.add_argument("name", nargs="?", help="file name (add) or name fragment "
                                           "(retire/revive/push/pull/diff/"
                                           "merge); bind: the Doc id or URL; "
                                           "resolve-comments: the "
                                           "first comment id")
    p.add_argument("more", nargs="*", metavar="MORE",
                   help="rename: the new file name; resolve-comments: "
                        "further comment ids")
    p.add_argument("--dry-run", action="store_true",
                   help="rename: show what would be renamed and carried; "
                        "write nothing")
    p.add_argument("--out", metavar="PATH",
                   help="merge: write the merge here (default "
                        "_drafts/<stem>.merged.md under the manuscript)")
    p.add_argument("--title", help="heading for a new document / Doc title "
                                   "(push, create-manuscript)")
    p.add_argument("--after", dest="doc_after", metavar="FILE",
                   help="add: the toc.toml file the new one follows, or "
                        "'start' (default: the end of toc.toml)")
    p.add_argument("--open", action="store_true",
                   help="open the Google Doc in your browser after push")
    p.add_argument("--force", action="store_true",
                   help="pull: take the Doc's version even if the local file "
                        "changed since the push (local edits stay in history); "
                        "bind: replace a master Doc already recorded; "
                        "rename: rename although an earlier file of the new "
                        "name left records behind (those that collide stay "
                        "under the old name)")
    p.add_argument("--rebuild", action="store_true",
                   help="push: rebuild the file's tab even though it carries "
                        "comments, accepting that their anchors are "
                        "orphaned (default: such tabs push surgically)")
    p.add_argument("--approve", action="store_true",
                   help="decide: approve the thread (apply and close)")
    p.add_argument("--decline", action="store_true",
                   help="decide: decline the thread (revert and close)")
    p.add_argument("--reason", help="decide: the author's reasoning, "
                                    "verbatim — feeds the scoped distiller")
    p.add_argument("--commenter", metavar="EMAIL",
                   help="share: the one reader to give comment access; "
                        "access: check that this reader is a commenter")
    p.add_argument("--json", action="store_true",
                   help="share, access: print the sharing report as JSON")
    p.add_argument("--stdin", action="store_true",
                   help="add: the new file's whole text, heading included, "
                        "on stdin")
    p.add_argument("--at", type=int, metavar="N",
                   help="read: the file's text at collected version N")
    p.add_argument("--no-comments", action="store_true",
                   help="pull: skip harvesting open Doc comments (default: "
                        "ingest new ones and leave them open as margin "
                        "threads)")
    p.set_defaults(func=cmd_doc)

    p = sub.add_parser(
        "sweep",
        help="sweep framework (docs/sweep-framework.md): hygiene + "
             "readiness (pure, zero tokens), ontology (narrowing auditor)")
    p.add_argument("action", choices=["hygiene", "readiness", "ontology"])
    p.add_argument("file", nargs="?",
                   help="ontology: audit this file (default: files changed "
                        "in the last collected revision)")
    p.add_argument("--apply", action="store_true",
                   help="hygiene: retire the ungrounded concepts and reject "
                        "the ungrounded edges (default: report only)")
    p.set_defaults(func=cmd_sweep)

    p = sub.add_parser(
        "lens",
        help="author-defined lenses (_lenses/*.md prompts, plus the shared "
             "library's): add, list, show, promote <name> (move into the "
             "library), "
             "run <name> <file> (outside the essay's workflow ('authorlm "
             "workflow'), so it always needs --skip-reason), register "
             "(external findings on stdin), "
             "review <n>, push <file> (staged lens edits → Doc forms), "
             "resolve <file> (read the tab back)")
    p.add_argument("action",
                   choices=["add", "list", "show", "promote", "run",
                            "register", "review", "push", "resolve",
                            "status", "sweep", "findings", "repair",
                            "unmark"])
    p.add_argument("--force", action="store_true",
                   help="unmark: rebuild the tab from the file even though "
                        "that loses edits typed in the tab since the push")
    p.add_argument("--dismiss", metavar="IDS",
                   help="repair: comma-separated judgment finding ids to "
                        "dismiss (with --reason); their tags are removed")
    p.add_argument("--reason", help="repair --dismiss: the author's reason, "
                                    "verbatim")
    p.add_argument("--all", action="store_true",
                   help="findings: include reviewed findings, not only open ones")
    p.add_argument("name", nargs="?",
                   help="lens name (add/show/run/register), finding index "
                        "(review), or manuscript file (push/resolve/"
                        "status/sweep)")
    p.add_argument("file", nargs="?", help="manuscript file (run/register)")
    p.add_argument("--native", action="store_true",
                   help="run/sweep: make the model call on the configured "
                        "[llm] model. WITHOUT it 'lens run' makes NO call: "
                        "it prints the payload for the chat agent or a "
                        "subagent to answer, then 'lens register'.")
    p.add_argument("--dry-run", action="store_true",
                   help="no-op alias: 'lens run' already makes no call")
    p.add_argument("--out", metavar="PATH",
                   help="run/sweep: write the printed payload(s) to this "
                        "path (sweep: a directory) instead of stdout")
    p.add_argument("--reply", metavar="PATH",
                   help="register: read the findings JSON from this file "
                        "instead of stdin")
    p.add_argument("--poem", metavar="N|TITLE",
                   help="run/register, poem-grain lenses: the one poem of "
                        "the verse file (number or title fragment); run "
                        "without it takes every poem, --out as a directory")
    p.add_argument("--supersede", action="store_true",
                   help="push/sweep/repair: withdraw lens forms already out "
                        "in the tab (any rewording typed inside them is "
                        "lost) and push the new ones")
    p.add_argument("--no-push", action="store_true",
                   help="run --native / register / sweep --native: record the "
                        "staged edits but do not push them to the Doc tab "
                        "(the local road; the Doc road is the default)")
    p.add_argument("--only", help="sweep: comma-separated lens names to run "
                                  "(the only way a library lens joins a "
                                  "sweep)")
    p.add_argument("--skip", help="sweep: comma-separated lens names to skip")
    p.add_argument("--accept", action="store_true")
    p.add_argument("--reject", action="store_true")
    p.add_argument("--modify", action="store_true")
    p.add_argument("--defer", action="store_true")
    p.add_argument("--explain", help="the author's reasoning, verbatim — "
                                     "the highest-value evidence")
    p.add_argument("--skip-reason", dest="skip_reason", metavar="SENTENCE",
                   help="run: run it outside the essay's workflow; one "
                        "sentence of why, recorded on the workflow as a skip")
    p.set_defaults(func=cmd_lens)

    p = sub.add_parser(
        "morph",
        help="paragraph-defect detection (design: docs/morph-design.md): "
             "run <file> [--full] — combined-call check of claim-before-"
             "evidence, discontinuity, specificity, and concept-invalidation "
             "against a fixed neighborhood window, pushed to the Doc in the "
             "same turn unless --no-push; push <file> retries/redoes that; "
             "resolve <file> reads the tab back and finalizes it (lens's "
             "own pattern, same tab, same rules); review <n> rules on one "
             "finding (accept/reject/modify/defer, same verb `lens review` "
             "uses). A [Judgment: …] tag morph plants is already resolved "
             "by the existing 'lens repair <file>' — its lookup is by "
             "finding id, not by kind, so no separate 'morph repair' verb "
             "is needed. 'morph status'/'morph findings' don't exist yet "
             "(lens's own are hardcoded to lens's kind).")
    p.add_argument("action", choices=["run", "push", "resolve", "review"])
    p.add_argument("name", nargs="?",
                   help="manuscript file (run/push/resolve), or finding "
                        "index/id (review)")
    p.add_argument("file", nargs="?", help="manuscript file (alt position)")
    p.add_argument("--full", action="store_true",
                   help="check every prose paragraph, not just ones changed "
                        "since the last collected version (needed for a "
                        "first pass, or a file with no collected history)")
    p.add_argument("--supersede", action="store_true",
                   help="push: withdraw morph forms already out in the tab "
                        "(any rewording typed inside them is lost) and push "
                        "the current ones")
    p.add_argument("--no-push", action="store_true",
                   help="run: stage the findings but don't push them to the "
                        "Doc in the same turn; 'morph push <file>' later")
    p.add_argument("--accept", action="store_true")
    p.add_argument("--reject", action="store_true")
    p.add_argument("--modify", action="store_true")
    p.add_argument("--defer", action="store_true")
    p.add_argument("--explain", help="the author's reasoning, verbatim — "
                                     "the highest-value evidence")
    p.set_defaults(func=cmd_morph)

    p = sub.add_parser(
        "interlocutor",
        help="a third-person critical reading of the whole book from inside "
             "one tradition (_interlocutors/<name>.md, TOML front matter): "
             "add, list, show <name>, draft <name> --engaged <essay> --out "
             "<p> (bootstrap payload for a new critic), run <name> [--file "
             "…] [--engaged …] [--position …] --out <p> (scan + payload, NO "
             "model call — a subagent reads it), import <name> <p> (verify "
             "the report beside the payload, land it in _critiques/, import "
             "the manifest as proposed intents)")
    p.add_argument("action",
                   choices=["add", "list", "show", "draft", "run", "import"])
    p.add_argument("name", nargs="?", help="interlocutor name")
    p.add_argument("target", nargs="?",
                   help="import: the payload path the run wrote")
    p.add_argument("--file", action="append", default=[],
                   help="run: narrow the scan to this chapter or part opener "
                        "(repeatable)")
    p.add_argument("--engaged", action="append", default=[],
                   help="an essay that already engages this interlocutor, "
                        "carried whole (repeatable; adds to the artifact's)")
    p.add_argument("--position", action="append", default=[],
                   help="an essay carried whole as the author's "
                        "authoritative position (repeatable; adds to the "
                        "artifact's)")
    p.add_argument("--out", help="draft/run: where to write the payload")
    p.add_argument("--max-terms", type=int, default=12,
                   help="run: terms shown per run, sampled when more have "
                        "hits (default 12; 0 = all)")
    p.add_argument("--max-per-term", type=int, default=6,
                   help="run: locations shown per term, sampled when more "
                        "exist (default 6; 0 = all)")
    p.add_argument("--seed", type=int,
                   help="run: reproduce an earlier run's sample (the seed "
                        "is printed and recorded in the report)")
    p.set_defaults(func=cmd_interlocutor)

    p = sub.add_parser(
        "filter",
        help="author-defined filters (_filters/*.md, TOML front matter): "
             "add, list, show, run <name> <file> (NO model call by "
             "default), record, edits, triage, push, settle, status, "
             "unmark, rollback, abandon",
        description=(
            "The filter pass. A LENS reads one essay whole and reports "
            "findings; a FILTER reads one essay UNIT BY UNIT and proposes "
            "an edit to each unit, conditioned on what came before.\n\n"
            "THROUGH THE WORKFLOW. Filters run inside the essay's workflow "
            "('authorlm workflow'), at its filters step. `filter run` and "
            "`filter prelude` run the old machinery, which does not read "
            "the workflow, so they always run outside it, even at the "
            "filters step: without --skip-reason \"<one sentence>\" they "
            "print how to start or continue the workflow; with it they run, "
            "recorded on the workflow as a skip. Later windows of the same "
            "filter on that workflow need no second reason.\n\n"
            "NOTE THE FLAG POLARITY, which is the OPPOSITE of 'write "
            "draft'. `filter run` makes NO model call: it prints the "
            "payload for the conversation to draft against. The billed "
            "path is `--native`, and it needs a [filtering] section that "
            "the shipped config deliberately does not have. `--dry-run` "
            "is accepted as a no-op alias for muscle memory.\n\n"
            "TWO ROADS TO THE AUTHOR'S EYES, and the run picks one by "
            "which verb it meets first. `filter resolve <essay>` is the "
            "LOCAL road and the default: the changes are applied (or, "
            "with --pause, written into the file as <<old>>{{new}} forms "
            "to read in Obsidian). `filter push <essay>` is the DOC road: "
            "the same forms go into the essay's tab of the master Doc, "
            "struck-through and green, the file on disk keeps the OLD "
            "text, and `filter resolve <essay>` later reads the tab back. "
            "Local is recommended — its whole state is described by the "
            "bytes on disk, and the Doc road's is not (a crash mid-recovery "
            "can leave forms in a tab that nothing on disk records; "
            "'doc push <essay>' rebuilds the tab from the pristine file). "
            "Once a run takes a road it keeps it; switching is "
            "resolve-then-rerun, never a flag. `filter apply [<name>] "
            "<essay>` is `record` and `push` under one name — the reply "
            "JSON on stdin, the proposals in the tab, one step. It does "
            "NOT draft: in chat mode `filter run` makes no model call, the "
            "assistant answers the payload in the conversation, and no CLI "
            "process can stand in for that. A partial run records and does "
            "not push, because the road is chosen once and a half-pushed "
            "essay has chosen it early."),
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("action",
                   choices=["add", "list", "show", "prelude", "run",
                            "record", "apply", "edits", "triage", "push",
                            "resolve", "status", "unmark", "rollback",
                            "abandon"])
    p.add_argument("name", nargs="?",
                   help="filter name (add/show/prelude/run); optional "
                        "elsewhere, to disambiguate two runs on one file")
    p.add_argument("file", nargs="?", help="the essay (one file per run)")
    p.add_argument("--window", type=int, default=None,
                   help="units per reply (default: all remaining)")
    p.add_argument("--from", type=int, default=None, dest="from_unit",
                   metavar="N", help="re-open the window at unit N")
    p.add_argument("--again", action="store_true",
                   help="run even though this filter already ran on this "
                        "exact text")
    p.add_argument("--native", action="store_true",
                   help="make the billed model call ([filtering] required; "
                        "absent by design)")
    p.add_argument("--dry-run", action="store_true", dest="dry_run",
                   help="no-op alias: 'filter run' already makes no call")
    p.add_argument("--replace", action="store_true",
                   help="prelude: rewrite the frozen registry (invalidates "
                        "this run's cached prefix)")
    p.add_argument("--pause", action="store_true",
                   help="settle: write the <<old>>{{new}} forms into the "
                        "file to read in Obsidian instead of applying")
    p.add_argument("--force", action="store_true",
                   help="unmark: required on the DOC road, where taking "
                        "the forms out of the tab destroys any rewording "
                        "the author did there and nothing else holds it")
    p.add_argument("--accept", nargs="*", metavar="N")
    p.add_argument("--reject", nargs="*", metavar="N")
    p.add_argument("--revise", nargs="*", metavar="N")
    p.add_argument("--undo", nargs="*", metavar="N")
    p.add_argument("--reason", help="the author's verbatim words for a "
                                    "rejection — the next run reads it")
    p.add_argument("--text", help="the author's own wording for a revision")
    p.add_argument("--skip-reason", dest="skip_reason", metavar="SENTENCE",
                   help="run, prelude: run it outside the essay's workflow; one "
                        "sentence of why, recorded on the workflow as a skip")
    p.set_defaults(func=cmd_filter)

    p = sub.add_parser(
        "export",
        help="publishing exports: md/docx/epub/pdf built locally (pandoc) "
             "with picked illustrations embedded, or a teleprompter docx "
             "of one file's 'voice: author' clips; --upload puts the "
             "result on Drive, and --as-doc makes it a Google Doc with a "
             "tab per file; settings in _exports/settings.toml",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="examples:\n"
               "  export docx --upload --as-doc      the book as a Google "
               "Doc, a tab per file, nested as in toc.toml\n"
               "  export docx --as-of 2026-10-02 --upload --as-doc   the book as it stood that day, its own Google Doc\n"
               "  export docx --chapters title,preface,chapter1 "
               "--page _drafts/note.md:after=title \\\n"
               "      --watermark 'Review copy for X' --upload --as-doc   "
               "one part, with a page the book does not have\n"
               "  export preflight --chapters a,b    the checks before "
               "publishing: builds the ebook of that part and\n"
               "      reports each check as ok, problem or not checked; "
               "exit 1 on any problem\n"
               "  export graphics --chapters a,b     a zip for a designer: the "
               "cover and each picture of that part at\n"
               "      full size, with a description of each\n"
               "  export proofread --chapters a,b --watermark 'Proofreading "
               "copy for X'   a Word copy for a proofreader\n"
               "      (Times New Roman 12, double-spaced, unless --format or "
               "--publishing-format says otherwise) and\n"
               "      a style sheet beside it\n"
               "  export doc-template                make (or count the tabs "
               "of) the Doc that gives those copies\n"
               "      their page numbers and diagonal watermark")
    p.add_argument("action",
                   choices=["show", "set", "check", "md", "docx", "epub",
                            "pdf", "teleprompter", "doc-template",
                            "graphics", "proofread", "preflight"])
    p.add_argument("key", nargs="?", help="setting name (set)")
    p.add_argument("value", nargs="?", help="setting value (set)")
    p.add_argument("--variant", choices=["images", "slots", "stripped"],
                   help="override the illustration variant for this export")
    p.add_argument("--chapters", action="append", metavar="FILE,FILE",
                   help="build only these chapters and everything filed "
                        "under them in the TOC (repeatable; .md optional)")
    p.add_argument("--file", metavar="PATH",
                   help="build exactly this one manuscript file on its "
                        "own, inside or outside the TOC (e.g. "
                        "papers/0-axioms.md), or a one-off markdown file "
                        "under the manuscript root that is not part of "
                        "the book (e.g. _drafts/excerpt.md); output named "
                        "by its stem (as a Google Doc, one tab)")
    p.add_argument("--page", action="append", metavar="PATH[:WHERE=FILE]",
                   help="add a markdown file the selection does not have "
                        "(under the manuscript folder, e.g. a note in "
                        "_drafts/) as a section of its own: "
                        "PATH:after=FILE, PATH:before=FILE, or PATH:for=FILE "
                        "to stand in for a file of the book; PATH alone goes "
                        "first. Repeatable; with --chapters or the whole "
                        "book")
    p.add_argument("--notice", metavar="TEXT",
                   help="review PDF only: a recipient-specific "
                        "confidentiality line, shown on the notice page "
                        "and in every page footer beside the standard "
                        "wording")
    p.add_argument("--watermark", metavar="TEXT",
                   help="docx or review PDF: draw TEXT faint and diagonal "
                        "behind every page and repeat it in the footer "
                        "beside the page number (e.g. 'Review copy for "
                        "Emma Tyler')")
    p.add_argument("--format", metavar="STRING",
                   help="docx only: manuscript formatting, e.g. "
                        "'font=Times New Roman; size=12; line-spacing=2' "
                        "(keys: font, size in pt, line-spacing as in Google "
                        "Docs, h1, h2 and h3 heading sizes in pt, "
                        "first-line-indent in inches, paragraph-space in pt "
                        "after a body paragraph); chapters then start on a "
                        "new page and body paragraphs take a half-inch "
                        "first-line indent unless first-line-indent=0")
    p.add_argument("--publishing-format", "--publishing_format",
                   dest="publishing_format", metavar="NAME",
                   help="docx, epub or print PDF (--print-ready): lay the "
                        "book out by a named stylesheet — shunn (Shunn "
                        "manuscript format), chicago (a Chicago-style "
                        "manuscript) or resume; default: the manuscript's "
                        "own ('export set publishing_format NAME'); "
                        "files in authorlm/publication/"
                        "formats/. Layout only; the words are untouched. "
                        "Output is named '<title> - <format>'")
    p.add_argument("--print-ready", action="store_true",
                   help="PDF only: omit the default confidential-review "
                        "notice page, footer, and watermark")
    p.add_argument("--upload", action="store_true",
                   help="also put the written file on Google Drive (the "
                        "manuscript's folder); re-uploading the same "
                        "output replaces it in place — same file, same "
                        "link")
    p.add_argument("--whole", action="store_true",
                   help="teleprompter only: the whole file read on camera "
                        "— the narrated prose as Body between the "
                        "'voice: author' clips")
    p.add_argument("--doc-name", metavar="TEXT",
                   help="with --as-doc: the Google Doc's name, which its "
                        "readers see; a later export without it keeps the "
                        "name (default: the book's title and the watermark)")
    p.add_argument("--as-doc", action="store_true",
                   help="with --upload, docx/teleprompter only: a Google "
                        "Doc instead of the .docx, with a tab per file of "
                        "the export, nested as in toc.toml and named by its "
                        "heading (one tab with --file, teleprompter or "
                        "--publishing-format)")
    p.add_argument("--as-of", metavar="YYYY-MM-DD",
                   help="md, docx, epub, pdf: the manuscript as it stood "
                        "when that day ended, from version history: its "
                        "table of contents then and the files it listed, "
                        "with today's export settings. Written beside "
                        "today's export with the day in its name; with "
                        "--upload --as-doc, its own Google Doc, named '<title> "
                        "as of <day>' unless --doc-name is given")
    p.add_argument("--force", action="store_true",
                   help="with --upload --as-doc: replace the Doc even though "
                        "readers have left comments or suggestions on it")
    p.add_argument("--drive-id", metavar="ID",
                   help="with --upload: replace this existing Drive file "
                        "(one uploaded by hand) and remember it for this "
                        "output")
    p.add_argument("--profile", choices=["book"], default=None,
                   help="PDF only: 'book' builds a print interior at the "
                        "manuscript's trim size (book class, mirrored "
                        "margins with a KDP gutter, running heads, "
                        "captions under the plates) — no review marks")
    p.set_defaults(func=cmd_export)

    p = sub.add_parser(
        "audio",
        help="the audiobook: export the manifests, audition voices, keep "
             "the cast and the ElevenLabs dictionary, check readiness, and "
             "generate, retake, stitch and see the takes "
             "(docs/audiobook-pipeline-design.md, audiobook-review-design.md)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="examples by action:\n"
               "  audio init                        seed _audio/audiobook.toml "
               "and cast.md (once)\n"
               "  audio export [--chapters F,F]     write audiobook.json and "
               "chapters/*.json (only what changed)\n"
               "  audio check                       is the audiobook ready, "
               "from the sources to audiostation's state\n"
               "  audio voices [--search WORDS] [--library]   free preview "
               "clips into the audition gallery\n"
               "  audio audition --cast narrator,3MTv… --file sermons.md "
               "--paragraphs 3-5   states the cost; --live renders the paid "
               "clips on the book's words\n"
               "  audio cast set herdsman --voice-id ID --voice 'Adam Stone' "
               "--stability 0.65\n"
               "  audio say Basilides --say \"buh-SIL-ih-deez,ba-SIL-i-deez\"   "
               "hear each respelling in a real sentence, in its voice, "
               "no dictionary push; states the cost, --live renders (paid), "
               "--settle --live keeps one\n"
               "  audio dictionary push             shows the diff between "
               "pronunciations.md and the named ElevenLabs dictionary; --live "
               "applies it\n"
               "  audio status [becker] [--find Basilides] [-v]   the board: "
               "takes, what moved since them, the stitch\n"
               "  audio generate becker --remaining   states the cost of every "
               "paragraph without a take; --live renders them (paid)\n"
               "  audio generate becker -p 12,14-16 --live   render those "
               "paragraphs (paid); a done one is skipped\n"
               "  audio retake becker -p 14 --live   re-render a paragraph that "
               "has a take (paid)\n"
               "  audio edges becker | --all [--dry-run]   cut the blip "
               "ElevenLabs leaves after the last word, fade each take's edges "
               "(free; raw takes kept)\n"
               "  audio stitch becker                one file, ffmpeg, "
               "loudness-normalised (free)\n"
               "  audio stitch becker --preview [--json]   the free stand-in "
               "narration from say previews\n"
               "  audio preview becker | --all       the free listen: macOS "
               "say, respellings substituted, one mp3 per paragraph\n"
               "  audio serve [--port 8792] [--no-open]   the review page on "
               "a loopback port; tailscale serve exposes it to the phone")
    p.add_argument("action",
                   choices=["init", "export", "check", "voices", "audition",
                            "cast", "dictionary", "say", "generate", "retake",
                            "edges", "stitch", "status", "preview", "serve"])
    p.add_argument("rest", nargs="*",
                   help="cast set <key>; dictionary push; say <term>; "
                        "generate/retake/stitch/status <chapter stem>")
    p.add_argument("--all", action="store_true",
                   help="preview, edges: every chapter of the book")
    p.add_argument("--host", default="127.0.0.1",
                   help="serve: bind address (default 127.0.0.1; the phone "
                        "comes in through tailscale serve)")
    p.add_argument("--port", type=int, default=8792,
                   help="serve: port (default 8792)")
    p.add_argument("--no-open", action="store_true", dest="no_open",
                   help="serve: do not open the browser")
    p.add_argument("--rebuild", action="store_true",
                   help="preview: re-render even where a preview exists "
                        "(free; macOS say)")
    p.add_argument("--preview", action="store_true",
                   help="stitch: join the chapter's free macOS say previews "
                        "(rendering any missing) into _audio/preview/chapters/"
                        "<stem>.mp3 with a <stem>.sections.json timing sidecar")
    p.add_argument("--json", action="store_true",
                   help="stitch --preview: print {path, duration_s, sections, rendered}")
    p.add_argument("--remaining", action="store_true",
                   help="generate: every paragraph of the chapter without a take")
    p.add_argument("--dry-run", action="store_true", dest="dry_run",
                   help="generate/retake/say/audition/dictionary push: "
                        "preview only, the same as leaving out --live; "
                        "edges: count what would be cleaned, write nothing")
    p.add_argument("--find", metavar="WORDS",
                   help="status: list the paragraphs whose text contains WORDS")
    p.add_argument("--verbose", "-v", action="store_true",
                   help="status: one line per paragraph")
    p.add_argument("--say", help="say: respelling(s) to try, comma-separated "
                                 "(default: the table's)")
    p.add_argument("--dictionary", action="store_true",
                   help="say: render the untouched sentence with the pushed "
                        "dictionary attached, to prove the rule fires")
    p.add_argument("--settle", action="store_true",
                   help="say: write the one --say into pronunciations.md")
    p.add_argument("--no-play", action="store_true", dest="no_play",
                   help="say: do not play the clips (afplay)")
    p.add_argument("--chapters", action="append", metavar="FILE,FILE",
                   help="export: rewrite only these chapter files")
    p.add_argument("--offline", action="store_true",
                   help="export: skip the ElevenLabs dictionary lookup")
    p.add_argument("--search", help="voices: words to match (name, labels; "
                                    "the library search with --library)")
    p.add_argument("--library", action="store_true",
                   help="voices: search the shared voice library instead "
                        "of the account")
    p.add_argument("--limit", type=int, default=12,
                   help="voices: at most this many (default 12)")
    p.add_argument("--cast", help="audition: cast keys or voice ids, "
                                  "comma-separated")
    p.add_argument("--text", help="audition: the words to render")
    p.add_argument("--file", help="audition: take the words from this file")
    p.add_argument("-p", "--paragraphs",
                   help="audition: N or N-M paragraph sections of --file; "
                        "generate/retake: paragraphs by number, 12,14-16, "
                        "or by id")
    p.add_argument("--label", help="audition: a word for the caption")
    p.add_argument("--quality", default="mp3_44100_64",
                   help="audition: output format (default mp3_44100_64)")
    p.add_argument("--voice-id", dest="voice_id",
                   help="cast set: the ElevenLabs voice id")
    p.add_argument("--voice", help="cast set: the voice's display name")
    p.add_argument("--model", help="cast set / audition: the model id")
    p.add_argument("--stability", type=float)
    p.add_argument("--similarity", type=float)
    p.add_argument("--speed", type=float)
    p.add_argument("--note", help="cast set: the role note")
    p.add_argument("--live", action="store_true",
                   help="generate/retake/say/audition/dictionary push: go "
                        "ahead (the renders bill ElevenLabs characters, push "
                        "changes the remote dictionary); without it they print "
                        "the cost or the plan and do nothing. A usage error on "
                        "every other audio action")
    p.set_defaults(func=cmd_audio)

    p = sub.add_parser(
        "audiostation",
        help="open the audiostation studio on this manuscript's _audio/ "
             "folder (a built .app, else the dev server; AUDIOSTATION_APP "
             "overrides)")
    p.add_argument("--dry-run", action="store_true", dest="dry_run",
                   help="print the launch command instead of running it")
    p.set_defaults(func=cmd_audiostation)

    p = sub.add_parser(
        "media",
        help="every clip, collage, montage and illustration, with what AuthorLM "
             "knows about it (docs/video-clips-design.md); read-only",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="examples:\n"
               "  media list                     all files\n"
               "  media list ecce-homo.md        one file\n"
               "  media list --key tired-man-office-dusk --json\n")
    p.add_argument("action", choices=["list"])
    p.add_argument("file", nargs="?", help="one file (default: all)")
    p.add_argument("--key", help="one entry by key")
    p.add_argument("--json", action="store_true",
                   help="the full entries, as podlm and agents read them")
    p.set_defaults(func=cmd_media)

    p = sub.add_parser(
        "clip",
        help="land a clip's spec, or write confirmed fields into its tag "
             "(docs/video-clips-design.md §8e)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="examples:\n"
               "  clip spec tired-man-at-a --file spec.md\n"
               "  clip set neo-answers-the-problem --youtube "
               "https://www.youtube.com/watch?v=cHZl2naX1Xk --start 2:43 "
               "--end 2:50\n"
               "  clip set kailash --clear end\n"
               "  clip resolve ecce-homo.md        file checked out: spec "
               "forms were written into the tab; this lands them\n"
               "  clip ensure man-at-desk --dry-run   model, length, cost, prompt\n"
               "  clip ensure man-at-desk --generate  start a take (billed)\n"
               "  clip job man-at-desk-20261017120000 check, download the take\n"
               "  clip pick man-at-desk --take 02\n"
               "  clip attach man-at-desk --file own.mp4\n"
               "  clip edit man-at-desk --take 02 --text \"warmer light\" "
               "--generate   revise an Omni take (billed)\n"
               "Keys: 'media list'. A clip gets its key at collect.")
    p.add_argument("action", choices=["spec", "set", "resolve", "ensure",
                                      "job", "pick", "attach", "edit"])
    p.add_argument("key", nargs="?",
                   help="spec/set: the clip's key (from 'media list'); "
                        "resolve: the file")
    p.add_argument("--batch", help="spec: a JSON file {key: spec} — staged "
                                   "together when the file is checked out")
    p.add_argument("--generate", action="store_true",
                   help="ensure: start a generation (billed), even when a "
                        "fresh take exists; edit: start the revision")
    p.add_argument("--dry-run", action="store_true", dest="dry_run",
                   help="ensure: show the model, length, cost and the exact "
                        "prompt; spend nothing")
    p.add_argument("--force", action="store_true",
                   help="ensure, edit: go ahead past a per-call or per-day "
                        "spend cap and print the cap it passed; only "
                        "--generate starts anything")
    p.add_argument("--model", help="ensure: a model other than the pin — a "
                                   "veo-3.1-* model or gemini-omni-1.1-flash")
    p.add_argument("--json", action="store_true",
                   help="ensure, edit: print the plan (and the started job) "
                        "as JSON, as podlm reads it")
    p.add_argument("--take", help="pick, edit: the take number (NN, iNN or eNN)")
    p.add_argument("--supersede", action="store_true",
                   help="spec, file checked out: withdraw this file's clip "
                        "forms already in the tab, then stage these")
    p.add_argument("--text", help="spec: the spec text; set: the on-screen "
                                  "words (text: field); edit: what to change")
    p.add_argument("--file", dest="spec_file", help="spec: read the spec "
                                                    "from this file")
    for name in ("youtube", "start", "end", "use", "cast", "prior", "look",
                 "audio"):
        p.add_argument(f"--{name}", help=f"set: the {name}: field"
                       + (" (mute | duck | full)" if name == "audio" else ""))
    p.add_argument("--clear", action="append", metavar="FIELD",
                   help="set: remove a field (repeatable)")
    p.set_defaults(func=cmd_clip)

    for kind, what, example in (
            ("footnote",
             "[Footnote: gist | label: XX] tags — inline requests for a "
             "footnote, drafted in chat, landed here: the tag becomes "
             "[^label] and the definition joins the file's block",
             "  footnote apply becker.md --tag 1 --text 'Ernest Becker, "
             "*The Denial of Death* (1973), ch. 2.'"),
            ("explain",
             "[Explain: gist] tags — inline requests for an explanatory "
             "passage, drafted in chat, landed here in place of the tag",
             "  explain apply becker.md --tag 1 --text 'A vital lie is …'"),
            ("suggestion",
             "[Suggestion: gist] tags — inline requests to EVALUATE the "
             "enclosing paragraph (alone on a line: the one before) and "
             "act on it as the gist says; drafted in chat, the agreed "
             "text REPLACES the paragraph here, or the tag is declined "
             "with a reason",
             "  suggestion apply becker.md --tag 1 --text 'The whole "
             "revised paragraph.' --decline 2='the claim is load-bearing'")):
        p = sub.add_parser(
            kind, help=what,
            formatter_class=argparse.RawDescriptionHelpFormatter,
            epilog="examples by action:\n"
                   f"  {kind} list [file]              open tags, per file "
                   "(collect and doc pull report them too)\n"
                   f"{example}\n"
                   f"  {kind} apply <file> --tag 'gist excerpt' --text …  "
                   "name the tag by an excerpt instead of its ordinal\n"
                   "  several --tag/--text pairs ride one command\n"
                   f"  {kind} resolve <file>            file checked out: "
                   "apply wrote <<tag>>{{new}} forms into the tab; this "
                   "reads the author's ruling back and lands it\n\n"
                   f"docs/{kind}-directive-design.md")
        p.add_argument("action", choices=["list", "apply", "resolve"])
        p.add_argument("file", nargs="?",
                       help="list: one file (default: all); apply/resolve: "
                            "the file")
        p.add_argument("--tag", action="append", metavar="N|EXCERPT",
                       help="apply: the tag's ordinal in the file (first "
                            "open tag is 1) or an unambiguous excerpt of "
                            "its gist (repeatable, paired with --text)")
        p.add_argument("--text", action="append", metavar="TEXT",
                       help="apply: the agreed text for the preceding --tag")
        p.add_argument("--footnote", action="append", metavar="TAG=TEXT",
                       help="explain apply only: a companion footnote for "
                            "the tag named by TAG (a --tag handle) — the "
                            "passage lands with its superscript, the "
                            "definition joins the file's block, same review")
        p.add_argument("--decline", action="append", metavar="TAG=REASON",
                       help="suggestion apply only: the suggestion was "
                            "evaluated and not taken — the tag goes, the "
                            "paragraph stays, the reason is recorded "
                            "(repeatable; TAG is an ordinal or gist excerpt)")
        p.add_argument("--from-json", metavar="PATH", dest="from_json",
                       help="apply: read the pairs from a JSON list of "
                            "{tag, text, footnote?} — the same as repeated "
                            "--tag/--text (and --footnote); not with them. "
                            "A suggestion entry may be {tag, decline: true, "
                            "reason}")
        p.set_defaults(func=cmd_directive)

    p = sub.add_parser(
        "revise",
        help="outside revisions on the Doc road: stage (JSON on stdin → "
             "pending forms in the file's tab), resolve (read the "
             "author's ruling back and land it), reconcile (forms against "
             "records and the file: what drifted) and withdraw",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="examples:\n"
               "  revise stage becker.md --origin harvest < revs.json\n"
               "      revs.json: [{\"old\": \"exact text\", \"new\": "
               "\"replacement\", \"note\": \"why\"},\n"
               "                  {\"old\": \"\", \"new\": \"an added "
               "paragraph\", \"after\": \"words of the paragraph it "
               "follows\"}]\n"
               "      \"after\" must be in exactly one paragraph "
               "(anchor_paragraph: N picks one if not)\n"
               "      a tab with other forms open takes these beside them\n"
               "  revise resolve becker.md --origin harvest\n"
               "      lands what the author left or reworded; an emptied "
               "form is declined\n"
               "  revise reconcile becker.md [--origin harvest] [--json]\n"
               "      forms with no record, records with no form, and "
               "records whose text\n"
               "      drifted, each with the closest paragraph now\n"
               "  revise withdraw becker.md --origin harvest --id dt-…\n"
               "      takes those forms out of the tab (keeping the old "
               "text) to stage again")
    p.add_argument("action",
                   choices=["stage", "resolve", "reconcile", "withdraw"])
    p.add_argument("file", help="the manuscript file")
    p.add_argument("--origin", metavar="NAME",
                   help="the caller's name; resolve lands only its forms. "
                        "Needed for stage, resolve and withdraw; narrows "
                        "reconcile")
    p.add_argument("--id", dest="ids", action="append", metavar="ID",
                   help="withdraw: only this record (repeatable)")
    p.add_argument("--json", action="store_true",
                   help="stage, resolve, reconcile: the result as JSON")
    p.set_defaults(func=cmd_revise)

    p = sub.add_parser(
        "illus",
        help="illustration slots ([Illustration: …] tags): list, render "
             "(LLM image → _illustrations/), pick a candidate, prune, "
             "prompt (the exact composed prompt a render would send)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="examples by action:\n"
               "  illus list                      slot status: rendered, "
               "picked, unrendered\n"
               "  illus render                    render every unrendered "
               "slot (one candidate each)\n"
               "  illus render pendulum -n 3      three candidates for the "
               "slot matching 'pendulum'\n"
               "  illus render pendulum --from 2  evolve candidate 2 under "
               "the current law\n"
               "  illus pick pendulum 2           pin candidate 2 (renders "
               "never move a pick)\n"
               "  illus prompt pendulum           show the exact composed "
               "prompt a render sends, with the attached plates\n"
               "  illus pin                       show (or stamp) this "
               "manuscript's illustration model and size\n"
               "  illus pin --model openai/gpt-image-2 --size 1024x1536   "
               "change the pin (an explicit act; renders never do)\n"
               "  illus render fear --model gemini/gemini-3-pro-image-preview"
               "   render OFF the pin, marked off-model\n"
               "  illus prune                     delete unpicked "
               "candidates and orphaned files\n"
               "  illus scan [file]               spot-finder: stage "
               "placement proposals (all main matter)\n"
               "  illus triage                    walk proposals one by "
               "one: k / v / r / s / x\n"
               "  illus externalize dial          move a description to "
               "_illustrations/prompts/<slug>.md (tag keeps excerpt ⇢ ref)\n"
               "  illus triage --accept 1 2 --revise 3 \"…\" --reject 4 "
               "--reason \"…\"   bulk verdicts\n"
               "  illus import '<fragment>' path.png   bring an image "
               "made outside AuthorLM into that slot as a candidate\n"
               "  illus versions                  list snapshots of "
               "_illustrations/prompts/ (recovery points before a pull)\n"
               "  illus restore                   restore prompts/ from "
               "the latest snapshot (prints the plan first)\n"
               "  illus restore --version 2       restore from a specific "
               "snapshot instead of the latest")
    p.add_argument("action",
                   choices=["list", "show", "render", "rerender", "pick",
                            "import", "prune", "prompt", "pin", "scan",
                            "triage", "externalize", "versions", "restore"])
    p.add_argument("name", nargs="?",
                   help="prompt fragment selecting a slot (render/pick); "
                        "render without it does every unrendered slot; "
                        "scan: one file (default: all main matter)")
    p.add_argument("candidate", nargs="?",
                   help="candidate number (pick), or the image file to "
                        "bring in (import)")
    p.add_argument("--caption",
                   help="import: set the slot's reader-facing caption")
    p.add_argument("-n", "--count", type=int, default=1,
                   help="render: how many candidates to generate")
    p.add_argument("--from", dest="from_n", type=int, metavar="N",
                   help="render: evolve candidate N under the current "
                        "illustration law (image-conditioned continuity)")
    p.add_argument("--model", metavar="MODEL",
                   help="render: this render on a model OTHER than the pin "
                        "(marked off-model); pin: set the pinned model")
    p.add_argument("--size", metavar="WxH",
                   help="render: an image size other than the pin (marked "
                        "off-model); pin: set the pinned size")
    p.add_argument("--local", action="store_true",
                   help="rerender: skip the Doc push at the end")
    p.add_argument("--accept", nargs="+", type=int, metavar="N",
                   help="triage: accept these proposal numbers")
    p.add_argument("--accept-all-except", nargs="*", type=int, metavar="N",
                   dest="accept_all_except",
                   help="triage: accept every open proposal except these")
    p.add_argument("--revise", nargs=2, metavar=("N", "DESC"),
                   action="append",
                   help="triage: accept N with a revised description "
                        "(modified acceptance — the diff is evidence)")
    p.add_argument("--reject", nargs="+", type=int, metavar="N",
                   help="triage: reject these proposal numbers")
    p.add_argument("--reason",
                   help="triage: the author's words for a rejection "
                        "(recorded verbatim as evidence)")
    p.add_argument("--version", type=int, metavar="N",
                   help="restore: snapshot version to restore from "
                        "(default: the latest); versions: ignored")
    p.set_defaults(func=cmd_illus)

    p = sub.add_parser(
        "profile",
        help="manuscript profiles: declared context (market intelligence, "
             "positioning) in _profiles/ — synced with a separate workspace Doc")
    p.add_argument("action", choices=["list", "show", "set", "push", "pull"])
    p.add_argument("key", nargs="?",
                   help="profile key, e.g. 'market' (set/show; optional for "
                        "push/pull)")
    p.set_defaults(func=cmd_profile)

    p = sub.add_parser(
        "extract",
        help="concept and edge extraction (docs/extraction-redesign.md): "
             "prints the per-section payloads; --native makes the calls")
    p.add_argument("target", nargs="*",
                   help="manuscript file(s); none = the sections changed "
                        "since the last extraction. Or: 'screened <file>' "
                        "(what the per-essay ceiling held back), 'runs', "
                        "'calibrate [--replay [file…]]', 'backup', "
                        "'migrate [--dry-run] [--undo ID]'")
    p.add_argument("--section", default=None,
                   help="one section of the file: its number ('3', '3.2' "
                        "for a part) or its heading's text")
    p.add_argument("--full", action="store_true",
                   help="every essay in reading order, not just changes")
    p.add_argument("--native", action="store_true",
                   help="make the model calls (needs [extraction] enabled)")
    p.add_argument("--replay", nargs="*", default=None, metavar="FILE",
                   help="with 'calibrate': replay the historical candidates "
                        "(of these essays, or all) through the gates and the "
                        "adjudicator against the author's verdicts, and "
                        "move the thresholds")
    p.add_argument("--gates-only", action="store_true",
                   help="with 'calibrate --replay': the deterministic half "
                        "alone — free, records nothing")
    p.add_argument("--adjudicator", default=None, metavar="MODEL",
                   help="the per-essay adjudicator's model for this run — "
                        "answers the run-time question non-interactively "
                        "(ruling §0.2)")
    p.add_argument("--dry-run", action="store_true",
                   help="with 'migrate': plan and report, write nothing")
    p.add_argument("--run", default=None, metavar="ID",
                   help="with 'migrate': the run id its rows are tagged "
                        "with (default migration-1)")
    p.add_argument("--undo", default=None, metavar="ID",
                   help="with 'migrate': reverse the migration run ID")
    p.set_defaults(func=cmd_extract)

    p = sub.add_parser("guide", help="generate editorial guidance (or abstain)")
    p.set_defaults(func=cmd_guide)

    p = sub.add_parser("review", help="review a suggestion from the latest batch")
    p.add_argument("index", type=int)
    p.add_argument("--accept", action="store_true")
    p.add_argument("--reject", action="store_true")
    p.add_argument("--modify", action="store_true")
    p.add_argument("--defer", action="store_true")
    p.add_argument("--explain", help="why — becomes the highest-quality evidence")
    p.set_defaults(func=cmd_review)

    p = sub.add_parser(
        "ask", help="one call to an outside model (default OpenAI's Sol, "
                    "medium reasoning) for a second opinion on a passage",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="example:\n"
               "  authorlm ask --system-file rules.md --file request.md\n"
               "  echo 'Improve this line: …' | authorlm ask --effort high")
    p.add_argument("--model", help="model id (default: [ask] model in "
                                   "config.toml, else openai/gpt-5.6-sol)")
    p.add_argument("--effort", choices=["low", "medium", "high"],
                   help="reasoning effort (default: [ask] effort, else medium)")
    p.add_argument("--system", help="the system text: constraints, voice, rules")
    p.add_argument("--system-file", help="read the system text from a file")
    p.add_argument("--file", help="read the request from a file (default stdin)")
    p.add_argument("--save", help="also save system, request and reply to this file")
    p.set_defaults(func=cmd_ask)

    p = sub.add_parser(
        "belief", help="list / answer questions / curate (retire, merge, convert)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="example:\n"
               "  belief list                     shows each belief's [id] and its\n"
               "                                  numbered open questions (Q1, Q2, …)\n"
               '  belief answer pol-d970 "Only inside worked examples" --index 2\n'
               "                                  closes Q2 of belief pol-d970; the\n"
               "                                  answer becomes declared evidence\n"
               '  belief retire pol-4c5d --reason "garbled inference"\n'
               '  belief demote pol-4c5d --reason "no longer stands behind it"\n'
               "                                  back to candidate — unlike retire, "
               "may re-validate\n"
               "  belief merge pol-8e69 pol-2c85  fold the duplicate (first) into\n"
               "                                  the canonical (second)\n"
               '  belief convert pol-3b85 --aspect formatting --guide "Essays"\n'
               "                                  belief becomes a ratified style\n"
               "                                  element; the belief is retired",
    )
    p.add_argument("action", choices=["list", "show", "answer", "retire",
                                      "demote", "merge", "convert"])
    p.add_argument("id", nargs="?",
                   help="belief id prefix, from 'belief list'")
    p.add_argument("answer", nargs="?",
                   help="answer text (answer) / canonical belief id (merge)")
    p.add_argument("--index", type=int, default=1,
                   help="which open question to answer — the Q number shown by "
                        "'belief list' (default 1)")
    p.add_argument("--reason", help="why (retire: required)")
    p.add_argument("--aspect", help="convert: style aspect for the new element")
    p.add_argument("--statement", help="convert: reworded statement "
                                       "(default: the belief statement)")
    p.add_argument("--guide", help="convert: owning style guide name")
    p.add_argument("--file", help="convert: file for a file-local element")
    p.add_argument("--notes", help="convert: free-text notes (inspect/avoid hints)")
    p.set_defaults(func=cmd_belief)

    p = sub.add_parser(
        "improve", help="self-improvement tasks: confirmed tool defects with repro",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="lifecycle: open → in_progress (run) → proposed (fixing agent)\n"
               "           → resolved (author closes) | dismissed (reason required)\n"
               "example:\n"
               "  improve add --title 'Gap false positive' --evidence '…' \\\n"
               "      --given '…' --observed '…' --expected '…'\n"
               "  improve run it-abc123          print the self-contained fix bundle\n"
               "  improve propose it-abc123 --note 'fix summary; test name'\n"
               "  improve close it-abc123        author confirms the proposed fix",
    )
    p.add_argument("action", choices=["add", "list", "show", "run",
                                      "propose", "close", "dismiss"])
    p.add_argument("id", nargs="?", help="task id prefix (from 'improve list')")
    p.add_argument("--title", help="one-line defect title (add)")
    p.add_argument("--evidence", help="what happened, with file:line specifics (add)")
    p.add_argument("--given", help="repro: input/state (add)")
    p.add_argument("--observed", help="repro: wrong behavior (add)")
    p.add_argument("--expected", help="repro: author's verdict, verbatim (add)")
    p.add_argument("--status", help="filter for list "
                                    "(open|in_progress|proposed|resolved|dismissed|active)")
    p.add_argument("--note", help="fix summary + test name (propose), confirmation "
                                  "note (close), or reason (dismiss)")
    p.set_defaults(func=cmd_improve)

    p = sub.add_parser(
        "requests",
        help="runs asked for on the Filters & lenses page, for a session "
             "to carry out (no model call)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="example:\n"
               "  requests list -m SMSTTD      what waits, with its verbs\n"
               "  requests list --all          every request and its state\n"
               "  requests cancel rq-abc123    take one off the list",
    )
    p.add_argument("action", nargs="?", default="list",
                   choices=["list", "cancel"])
    p.add_argument("id", nargs="?", help="request id prefix (cancel)")
    p.add_argument("--all", action="store_true",
                   help="list: also the requests already carried out")
    p.set_defaults(func=cmd_requests)

    p = sub.add_parser("shell", help="interactive authoring session (briefing + auto-collect)")
    p.add_argument("--no-watch", action="store_true", help="disable the file watcher")
    p.add_argument("--debounce", type=float, default=3.0,
                   help="seconds of quiet before auto-collect (default 3)")
    p.set_defaults(func=cmd_shell)

    p = sub.add_parser("watch", help="auto-collect on manuscript changes (Ctrl-C to stop)")
    p.add_argument("--debounce", type=float, default=3.0)
    p.add_argument("--interval", type=float, default=1.0)
    p.set_defaults(func=cmd_watch)

    p = sub.add_parser("export-obsidian",
                       help="export the Concept Graph as wikilinked Obsidian notes")
    p.add_argument("--dir", help="output directory (default: <manuscript>/_concepts)")
    p.set_defaults(func=cmd_export_obsidian)

    p = sub.add_parser("help", help="list commands, or show one command's options")
    p.add_argument("topic", nargs="?", help="command name")
    p.set_defaults(func=cmd_help)

    p = sub.add_parser("completion",
                       help="print the bash completion script (eval it in ~/.bash_profile)")
    p.add_argument("shell_name", nargs="?", default="bash", choices=["bash"])
    p.set_defaults(func=cmd_completion)

    p = sub.add_parser("_manuscripts")  # hidden: completion helper
    p.set_defaults(func=cmd_manuscripts)

    p = sub.add_parser("_ids")  # hidden: completion helper
    p.add_argument("kind", choices=["intents", "beliefs", "concepts",
                                    "confirmables", "edges", "docs", "docs-retired",
                                    "proposals"])
    p.set_defaults(func=cmd_ids)

    p = sub.add_parser("analyze",
                       help="infer editorial decisions/patterns from closed episodes "
                            "(runs automatically at intent complete / session end)")
    p.set_defaults(func=cmd_analyze)

    p = sub.add_parser("plan",
                       help="writing plan: what to write next and where it "
                            "belongs (graph + TOC placement)")
    p.set_defaults(func=cmd_plan)

    p = sub.add_parser("proposal",
                       help="review conflicts between new material and settled knowledge")
    p.add_argument("action",
                   choices=["list", "show", "review", "reconcile", "screen",
                            "dedupe", "accept", "edge", "dismiss"])
    p.add_argument("id", nargs="?", help="proposal id prefix (accept/edge/dismiss)")
    p.add_argument("--belief", help="list: expand the fold this belief cut — "
                                    "accepting one of them contradicts it")
    p.add_argument("--apply", action="store_true",
                   help="dedupe: actually fold the restatements (default is "
                        "a dry run that changes nothing)")
    p.add_argument("--dry-run", action="store_true",
                   help="reconcile: report without changing anything")
    p.add_argument("--why", help="reason when dismissing (recorded as evidence)")
    p.set_defaults(func=cmd_proposal)

    p = sub.add_parser("style", help="style guides: ratified prose law per file")
    p.add_argument("action",
                   choices=["guides", "guide", "attach", "add", "show", "retire",
                            "unretire", "edit", "history", "move", "copy",
                            "guide-move", "guide-rename", "snapshot"])
    p.add_argument("params", nargs="*",
                   help="guide: <name>; attach: <file> <guide>; "
                        "add: <aspect> \"statement\"; show: <file>; "
                        "retire/unretire/edit/history/move/copy: <id>; "
                        "guide-move: <guide>; "
                        "guide-rename: <guide> \"<new name>\"; "
                        "snapshot: <name> | list | show <name> | "
                        "restore <name>")
    p.add_argument("--note", help="snapshot: a note kept with the snapshot")
    p.add_argument("--dry-run", dest="dry_run", action="store_true",
                   help="snapshot restore: print what would change, change nothing")
    p.add_argument("--parent", help="guide / guide-move: parent guide name")
    p.add_argument("--guide", help="add/move/copy: owning guide name")
    p.add_argument("--file", help="add/move/copy: file for a file-local element")
    p.add_argument("--notes", help="add/edit: free-text notes (inspect/avoid "
                                   "hints); edit --notes '' clears them")
    p.add_argument("--statement", help="edit: the new statement (same id, "
                                       "version + 1, old wording kept in history)")
    p.add_argument("--aspect", help="edit: the new aspect")
    p.add_argument("--why", help="retire/unretire: the reason, kept in history")
    p.add_argument("--replaced-by", dest="replaced_by",
                   help="retire: id (prefix) of the law that replaces this one")
    p.add_argument("--overrides",
                   help="add/edit: id (prefix) of the inherited element this displaces, "
                        "or default:<key> for a workspace default, or "
                        "lint:what-opener / lint:this-not-that to free the law's "
                        "files from that lint check; a comma list "
                        "displaces several; edit --overrides '' clears it")
    p.set_defaults(func=cmd_style)

    p = sub.add_parser("comic", help="comic strips: new, draft (and review), review, pick, render, check, publish")
    p.add_argument("action", choices=["list", "new", "draft", "review", "pick", "render", "check", "publish"])
    p.add_argument("params", nargs="*",
                   help='new: "<title>" <exchange file>; draft/review/check/publish: <stem>; '
                        "pick: <stem> <take number>; render: <stem> <panel number>")
    p.add_argument("--note", help="render: a one-off direction for this render only")
    p.add_argument("--count", type=int, default=2, help="render: candidates (default 2)")
    p.add_argument("--final", action="store_true", help="check: also the export checks")
    p.add_argument("--live", action="store_true",
                   help="publish: open the site PR (default prints the plan only)")
    p.set_defaults(func=cmd_comic)

    p = sub.add_parser("status", help="show current state")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser(
        "doctor",
        help="check the install: each check with its state, detail and fix; "
             "exit 1 when one fails (now: each web page is built and not "
             "older than its sources, the claude-headless engine finds "
             "`claude`, and every workflow decision promoted to a style law "
             "names a law that exists; with -m, every form in the manuscript's Doc tabs has its open record and every open record its form). Example: authorlm doctor -m SMSTTD --json")
    p.add_argument("--json", action="store_true", dest="as_json",
                   help="print the checks as JSON")
    p.set_defaults(func=cmd_doctor)

    p = sub.add_parser("log", help="narrative log of recent transitions")
    p.add_argument("--limit", type=int, default=20)
    p.set_defaults(func=cmd_log)

    p = sub.add_parser("dbperf",
                       help="database performance log: top queries, the "
                            "per-day trend, the slow log")
    p.add_argument("--days", type=int, default=7,
                   help="window to report over (default 7)")
    p.add_argument("--top", type=int, default=10,
                   help="how many query shapes per table (default 10)")
    p.set_defaults(func=cmd_dbperf)

    p = sub.add_parser(
        "version-store",
        help="version history storage: convert a workspace to one copy of "
             "each file text, or check every version reads back whole")
    p.add_argument("action", choices=["convert", "check"])
    p.add_argument("--vacuum", action="store_true",
                   help="convert: afterwards, give the freed space back to "
                        "the disk (rewrites the database file)")
    p.set_defaults(func=cmd_version_store)

    p = sub.add_parser("usage",
                       help="the usage ledger: estimated API spend, chat "
                            "consumption, the per-day trend")
    p.add_argument("--days", type=int, default=7,
                   help="window to report over (default 7)")
    p.add_argument("--top", type=int, default=10,
                   help="how many rows per table (default 10)")
    p.add_argument("--by", default="purpose|model",
                   choices=["purpose|model", "client", "purpose", "model",
                            "day", "verb"],
                   help="how to partition the API spend table")
    p.add_argument("--sweep", action="store_true",
                   help="close the books first: force a chat sweep of "
                        "every live session before reporting")
    p.add_argument("--json", action="store_true",
                   help="emit the raw ledger entries instead of the "
                        "rendering")
    p.set_defaults(func=cmd_usage)

    p = sub.add_parser("provenance",
                       help="which chat session touched an object")
    p.add_argument("id", nargs="?",
                   help="id prefix: wu- / di- / gd- / s- / ev- / concept id")
    p.add_argument("--client", help="invert: what did this chat touch")
    p.add_argument("--clients", action="store_true",
                   help="list known clients, newest first")
    p.set_defaults(func=cmd_provenance)

    # Hidden: the target of a chat engine's own session hooks, not a verb
    # the author types. Hooks execute code, so registration stays
    # explicit — `--print-setup` prints the snippet to paste.
    p = sub.add_parser("client-hook")  # hidden: a chat engine's hook target
    p.add_argument("--end", action="store_true")
    p.add_argument("--print-setup", dest="print_setup", action="store_true")
    p.set_defaults(func=cmd_client_hook)

    p = sub.add_parser(
        "history",
        help="list/show/restore collected manuscript versions; 'file' prints "
             "one file as it stood at a date",
        epilog="example: authorlm history file recap-sermon-three.md "
               "--as-of 2026-10-10 -m SMSTTD")
    p.add_argument("action", nargs="?", default="list",
                   choices=["list", "show", "restore", "file"])
    p.add_argument("version", nargs="?", metavar="version-or-file",
                   help="version number, e.g. '3' or 'v3' (show/restore); "
                        "the file's name (file)")
    p.add_argument("--as-of", dest="as_of",
                   help="file: the date, YYYY-MM-DD (the whole day) or "
                        "YYYY-MM-DDTHH:MM, local time unless it ends in Z")
    p.add_argument("--section", type=int,
                   help="file: only this section of it, numbered from 1")
    p.set_defaults(func=cmd_history)

    return parser


def _dispatch(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    # Global home database: unless -w is given, data lives in ~/.authorlm so
    # every command works from any directory and manuscripts can live anywhere.
    workspace, args.workspace_source = api.resolve_workspace(
        getattr(args, "workspace", None))
    args.workspace = str(workspace)
    # Destructure the concept subcommand's free-form positionals per action.
    if args.command == "concept":
        if args.action == "reject":
            args.action = "reject-edge"  # alias
        params = args.params
        args.name = params[0] if params else None
        args.relation = params[1] if len(params) > 1 else None
        args.to_name = params[2] if len(params) > 2 else None
        args.names = params
        if (args.deterministic or args.apply) and args.action != "triage":
            sys.exit("usage: concept triage --deterministic [--apply] "
                     "[--nodes|--edges]")
        if args.apply and not args.deterministic:
            sys.exit("error: concept triage --apply requires --deterministic")
        if args.action == "link":
            if len(params) != 3:
                sys.exit("usage: concept link <from> <relation> <to>")
            args.from_name = args.name
        if args.action in ("add", "reject-edge", "show", "unconfirm") and not args.name:
            sys.exit(f"usage: concept {args.action} <name-or-id-prefix>")
        if args.action == "confirm" and not (args.name or args.all or args.all_kind):
            sys.exit("usage: concept confirm <name-or-edge-prefix> | --all | --all-kind KIND")
        if args.action == "revive" and not args.names:
            sys.exit("usage: concept revive <name>…")
        if args.action == "retire" and not (args.names or args.all_kind):
            sys.exit("usage: concept retire <name>… | --all-kind KIND")
        if args.action == "edit" and not (args.name and (args.notes is not None or args.kind)):
            sys.exit("usage: concept edit <name> --notes \"...\" [--kind KIND]")
        if args.action == "alias" and len(params) < 2 \
                and not getattr(args, "remove", None):
            sys.exit("usage: concept alias <name> <alias>… "
                     "| concept alias <name> --remove <alias>…")
        if args.action == "merge" and len(params) != 2:
            sys.exit("usage: concept merge <canonical> <duplicate>")
    if args.command == "style":
        required = {"guide": 1, "attach": 2, "add": 2, "show": 1, "retire": 1,
                    "unretire": 1, "edit": 1, "history": 1, "move": 1, "copy": 1,
                    "snapshot": 1}
        if len(args.params) < required.get(args.action, 0):
            sys.exit(f"usage: style {args.action} — see 'style --help'")
        if args.action == "add" and bool(args.guide) == bool(args.file):
            sys.exit('usage: style add <aspect> "statement" '
                     "--guide NAME | --file FILE")
    if args.command == "proposal" and args.action in ("accept", "edge", "dismiss") and not args.id:
        sys.exit(f"usage: proposal {args.action} <id-prefix>")
    if args.command == "intent" and args.action == "retire":
        args.action = "abandon"  # alias, matching 'concept retire' muscle memory
    if args.command == "intent" and args.action in ("declare", "complete", "abandon") and not args.statement:
        sys.exit(f"usage: intent {args.action} <statement-or-id>")
    if args.command == "intent" and args.action in ("complete", "abandon"):
        args.id = args.statement
    if (args.command == "intent" and args.action == "scope"
            and not args.triage
            and not (args.scope or args.chapter or args.manuscript_wide)):
        sys.exit("usage: intent scope <id-prefix> --scope FILE | "
                 "--chapter OPENER | --book-wide  (or --triage to see the "
                 "evidence for every unplaced intent)")
    if args.command == "belief" and args.action == "answer" and not (args.id and args.answer):
        sys.exit("usage: belief answer <id-prefix> \"answer text\"")
    if args.command == "belief" and args.action == "retire" and not (args.id and args.reason):
        sys.exit('usage: belief retire <id-prefix> --reason "why"')
    if args.command == "belief" and args.action == "demote" and not (args.id and args.reason):
        sys.exit('usage: belief demote <id-prefix> --reason "why"')
    if args.command == "belief" and args.action == "merge" and not (args.id and args.answer):
        sys.exit("usage: belief merge <duplicate-id-prefix> <canonical-id-prefix>")
    if args.command == "belief" and args.action == "convert" and not (args.id and args.aspect):
        sys.exit("usage: belief convert <id-prefix> --aspect ASPECT "
                 "[--guide NAME | --file FILE]")
    import time as _time

    from . import dbperf, tracelog, usage

    def _trace(ok: bool, error: str | None = None) -> None:
        tracelog.record(
            args.command, surface="cli",
            workspace=getattr(args, "workspace", None),
            action=getattr(args, "action", None),
            manuscript=getattr(args, "manuscript", None),
            duration_ms=int((_time.monotonic() - t0) * 1000),
            ok=ok, error=error)
        # The database perf log's aggregate line for this invocation.
        # Here rather than in `main`, because every exit path out of the
        # verb — including the `sys.exit`s this module leans on — passes
        # through `_trace`. `dbperf`'s own atexit hook is the backstop.
        # Named by command+action, never raw argv: an intent statement is
        # a positional argument and does not belong in a telemetry log.
        label = " ".join(
            str(p) for p in (args.command, getattr(args, "action", None)) if p)
        dbperf.flush(label)
        # The usage ledger's aggregate line, on the same terms and named
        # by the same label.
        usage.flush(label)
        # And the chat sweep: opportunistic, rate-limited to one sweep per
        # session per [usage] sweep_interval_seconds, and scoped to the
        # chat that is right now driving AuthorLM. No daemon, no thread,
        # no cron — between sweeps the cost is one `stat`.
        usage.sweep_opportunistic(getattr(args, "workspace", None))

    # Resolve the client ONCE for this invocation, before the verb runs —
    # the per-invocation stamp, never a per-"current client" ambient read.
    clients.configure(
        surface="cli", workspace=getattr(args, "workspace", None),
        verb=" ".join(str(p) for p in (args.command,
                                       getattr(args, "action", None)) if p))

    t0 = _time.monotonic()
    try:
        args.func(args)
    except BrokenPipeError:
        # A downstream reader closed the pipe — `| head`, or quitting `less`
        # early. Ordinary use of a listing command, not an error.
        _trace(True)
        raise
    except BaseException as err:
        clean_exit = isinstance(err, SystemExit) and not err.code
        _trace(clean_exit, None if clean_exit
               else f"{type(err).__name__}: {err}")
        raise
    _trace(True)


def main(argv: list[str] | None = None) -> None:
    """Entry point. Wraps dispatch so a closed downstream pipe (`| head`,
    quitting `less`) exits quietly.

    BrokenPipeError has to be handled in TWO places, which is why the naive
    try/except around the command is not enough: it can surface while the
    command writes, but for short output it stays buffered and only surfaces
    when the interpreter flushes stdout at shutdown — printing "Exception
    ignored in: <_io.TextIOWrapper>" with no traceback and no way to catch
    it. Flushing here, inside our own guard, gives that flush nothing left
    to fail on; pointing the fd at devnull covers anything written later."""
    try:
        _dispatch(argv)
    except BrokenPipeError:
        _silence_stdout()
        sys.exit(0)
    try:
        sys.stdout.flush()
    except BrokenPipeError:
        _silence_stdout()
        sys.exit(0)


def _silence_stdout() -> None:
    try:
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, sys.stdout.fileno())
    except Exception:  # noqa: BLE001 - a captured stdout has no fileno()
        pass


if __name__ == "__main__":
    main()
