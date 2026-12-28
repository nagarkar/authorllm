"""Comments on a paragraph of the audiobook page, answered by an agent.

The author, listening to a chapter, writes a comment or a question on one
paragraph card (owner, 2026-12-15: "In any paragraph, I'd like to add a
comment or a question and have the agent respond to it ... The response
can be a form added ... or it may just be an inline edit that shows up
directly. If I ask for an inline edit, that should done. Default is a
form."; and: "if the commetn or equestion requires a chagne in the course,
you can direct me to a cluade chat session for a more detailed deep
dive."). The page's methods (`METHODS`, reached through
`audiobook.dispatch`):

    comments {stem}                       -> the chapter's threads
    comment {stem, id, text, thread?, confirmed?} -> the comment, running
    commentRetry {comment}                -> the same comment, running again
    commentApply {comment}                -> its proposed wording, applied
    commentDismiss {thread}               -> the thread hidden (not deleted)
    commentLgtm {thread}                  -> its form accepted, the thread
                                             hidden, the file's merge queued
    commentRestore {thread}               -> a dismissed thread shown again

**One row per comment** (`paragraph_comments`, db.py): the author's words,
then the agent's answer on the same row. A follow-up is another row of the
same thread. The row is also the attempt: `running` while the turn runs on
its own thread, `done`, or `failed` with the error. A row left `running`
by a server process that is gone is marked failed, "interrupted", when
next read; the page shows it with Retry, never as still working.

**One engine turn per comment** on the engines layer (engines/base.py), as
a turn kind of its own: prompts/paragraph-comment.md is the protocol and
`REPLY_SCHEMA` here the reply. The engine is `[engines] comment_engine` in
authorlm/config.toml (global; default `claude-headless`, the subscription)
with `[engines] comment_model` (default: that engine's own default model).
A billed engine (`BILLED`) is never started by a comment alone: `comment`
answers `{needsConfirm, estimate}` and runs only when sent again with
`confirmed`. The agent gets the style rules in force for the chapter, the
manuscript's reference material (reference.py: whole when it fits one
turn, else the chapter's own source and the `whole` files whole and the
rest by read request), the chapter, the paragraph and the thread so far.

**The four outcomes** (the agent picks one; `_apply` carries it out):

- `answer`: words only.
- `form` (the default for a change): staged with `api.stage_revisions`
  under origin `ORIGIN`; the answer links to the Merge forms page for the
  file. When the manuscript has no master Doc, the file no tab, or the
  staging fails, the proposed wording stays in the thread with the reason
  and can be applied as an inline edit (`commentApply`).
- `inline`: only when the comment asks for it. Written through
  `Session.edit`, the page's own edit; the row keeps the old and the new
  text. On a generated manuscript (reference.toml `[generated]`) the
  answer adds that the edit is lost when the chapter is generated again,
  with a ready prompt to carry it to the source.
- `chat`: the comment needs more than one paragraph can carry (a change
  to the source, a restructure). No edit, no form: one sentence of why and
  a ready prompt for a Claude session.

**LGTM** (`lgtm`): the answer shows the proposed wording, so the author can
accept it there. The form is ruled accepted as Merge forms would (`decide`,
on the newest wording the thread shows: a later answer's rewrite of the same
paragraph, which could not be a second form while the first was open, is
ruled as that form's edit), the thread is hidden, and the file's
merge joins that page's queue. What became of it is kept on the comment's
row (`detail.lgtm`): `merging`; `held` when another form of the file has no
ruling yet, since a merge lands every form in the tab, so this one lands
with them; `stopped` with the reason when the merge could not land it, and
the thread is then shown again, so a failure is never hidden with it.

**Finding the paragraph again** (`threads`). A paragraph's id hashes its
text, so an edit gives it a new one. A thread keeps the id and the spoken
text of its paragraph and is matched by id, else by exact text, else (an
inline edit made from the thread itself) by the paragraph's place, and is
then moved to the paragraph found. A thread that matches nothing is shown
at the top of the chapter, on its earlier wording.

Terms:
- **thread**: a comment, its answer and the follow-ups on one paragraph.
- **ready prompt**: text the author pastes into a Claude session to carry
  a comment further than this page does.
"""

from __future__ import annotations

import json
import os
import re
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

from . import api, reference
from .db import Database, ko_fields, loads, now_iso

METHODS = ("comments", "comment", "commentRetry", "commentApply",
           "commentDismiss", "commentRestore", "commentLgtm")
ORIGIN = "paragraph-comment"
OUTCOMES = ("answer", "form", "inline", "chat")
PROMPT_FILE = Path(__file__).resolve().parent / "prompts" / "paragraph-comment.md"

DEFAULT_ENGINE = "claude-headless"
ENGINE_KEY = "comment_engine"
MODEL_KEY = "comment_model"
BILLED = ("openai-api",)
CHARS_PER_TOKEN = 4
OUTPUT_TOKENS = 800

REPLY_SCHEMA: dict = {
    "type": "object",
    "properties": {
        "outcome": {"type": "string", "enum": list(OUTCOMES)},
        "text": {"type": "string",
                 "description": "What the author reads under his comment. "
                                "Plain, short prose."},
        "proposed": {"type": ["string", "null"],
                     "description": "For form and inline: the paragraph's "
                                    "new markdown, whole. null otherwise."},
        "reason": {"type": "string",
                   "description": "For form and inline: the one-line why. "
                                  "\"\" otherwise."},
        "chat_request": {"type": "string",
                         "description": "For chat: what the longer session "
                                        "should do. \"\" otherwise."},
    },
    "required": ["outcome", "text", "proposed", "reason", "chat_request"],
    "additionalProperties": False,
}

OWNER = f"{os.getpid()}:{uuid.uuid4().hex[:8]}"
_LIVE: dict[str, threading.Thread] = {}
INTERRUPTED = ("interrupted: the server stopped while the agent was "
               "answering. Retry sends the comment again")
# The owner's vocabulary rule: the verb for turning something down, and its
# noun, are never shown to him. A reply that uses one is reworded.
_BANNED = re.compile(r"\bref" r"us(?:es|ed|e|ing|al)\b", re.I)
_REWORD = {"es": "declines", "ed": "declined", "e": "decline",
           "ing": "declining", "al": "unwillingness"}


def plain_words(text: str) -> str:
    def swap(m: re.Match) -> str:
        word = _REWORD[m.group(0)[5:].lower()]
        return word.capitalize() if m.group(0)[0].isupper() else word
    return _BANNED.sub(swap, text or "")


# ------------------------------------------------------------ the engine

def engine_choice(config: dict | None = None) -> tuple[str, str]:
    """(engine, model) for a comment's turn: `[engines] comment_engine`
    and `comment_model` in authorlm/config.toml (global). Defaults:
    DEFAULT_ENGINE, and "" (the engine's own default model)."""
    if config is None:
        from .engines import _config

        config = _config()
    section = config.get("engines") or {}
    return (str(section.get(ENGINE_KEY) or DEFAULT_ENGINE),
            str(section.get(MODEL_KEY) or ""))


def _make_engine(name: str, model: str):
    """From the workflow's registry, as the Workflows page does
    (workflow_page._engine): a test's fake registered there is the one
    made."""
    from .workflow import contract
    try:
        from . import engines  # noqa: F401  (fills the registry)
    except ImportError:
        pass
    return contract.make_engine(name, model)


def estimate(engine: str, model: str, chars: int) -> dict:
    """What one comment's turn on a billed engine costs, from the size of
    what is sent: a floor (the reads the agent makes add to it)."""
    from .engines import default_model
    from .engines.openai_api import price_usd

    model = model or default_model(engine) or ""
    tokens_in = chars // CHARS_PER_TOKEN
    dollars = price_usd(model, tokens_in, 0, OUTPUT_TOKENS) if model else None
    return {"engine": engine, "model": model, "input": tokens_in,
            "output": OUTPUT_TOKENS, "dollars": dollars,
            "why": "" if dollars is not None else
            (f"no price known for '{model}'" if model else "no model named")}


# ------------------------------------------------------------ the context

def _tilde(path: Path | str) -> str:
    text, home = str(path), str(Path.home())
    return "~" + text[len(home):] if text == home or text.startswith(home + os.sep) \
        else text


def _chapter(s, stem: str) -> tuple[dict, list[dict]]:
    from . import generation as gen

    chapter = gen.load_chapter(s.root, gen.load_book(s.root), stem)
    return chapter, gen.speech_of(chapter)


def _stem_now(s, row: dict) -> str:
    """The chapter a row belongs to, by its file: a rename carries the
    row's `file` (docs.NAME_COLUMNS), and the chapter's stem on the page
    follows the file, so the stem recorded with the row may be an old one."""
    from . import generation as gen

    book = gen.load_book(s.root)
    for stem, rel in gen.chapter_files(book):
        try:
            chapter = json.loads((s.root / rel).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if chapter.get("file") == row["file"]:
            return stem
    return row["stem"]


def _generated_note(ref: reference.Reference) -> str:
    g = ref.generated
    if not g:
        return ""
    return ("This manuscript's chapters are generated"
            + (f" from {g['from']}" if g["from"] else "")
            + (f" by {g['by']}" if g["by"] else "") + ".")


def standing_blocks(db: Database, manuscript: dict, file: str,
                    ref: reference.Reference, plan: dict) -> list[str]:
    """What does not change from turn to turn of a thread: the style rules
    as every engine turn gets them (`styles.render`), the reference
    material, and the note that the manuscript is generated."""
    from . import styles

    blocks = []
    rules = styles.render(db, manuscript["id"], file)
    if rules:
        blocks.append(rules)
    if ref.files:
        blocks.append(
            "REFERENCE MATERIAL. The files below are reference: text to stay "
            "consistent with, never text to edit. "
            + ("Every file is given whole." if plan["all"] else
               f"Together they are larger than one turn carries "
               f"({plan['chars']:,} characters against {plan['limit']:,}), so "
               f"{len(plan['whole'])} are given whole and "
               f"{len(plan['on_request'])} are listed by name: read one with "
               "reference_text before you answer from it."))
        for f in plan["whole"]:
            mark = " (the source of this chapter)" if f is plan["source"] else ""
            blocks.append(f"REFERENCE, whole: {f.name}{mark}\n\n{f.text()}")
        if plan["on_request"]:
            blocks.append("REFERENCE, by name (reference_text reads one):\n"
                          + "\n".join(f"- {f.name} ({f.chars:,} characters)"
                                      for f in plan["on_request"]))
    note = _generated_note(ref)
    if note:
        blocks.append(note + " A change made to a chapter here is lost when "
                      "the chapter is generated again; a lasting change "
                      "belongs in that source.")
    return blocks


def _message(s, chapter: dict, speech: dict, ordinal: int | None,
             found: dict | None, comment: str, follow_up: bool) -> str:
    root = Path(s.manuscript["path"])
    names = [chapter["file"], *chapter.get("continuations", [])]
    parts = []
    for name in names:
        try:
            text = (root / name).read_text(encoding="utf-8")
        except OSError:
            text = "(missing on disk)"
        parts.append(f"THE CHAPTER, {name}, as it now stands:\n\n{text}")
    para = [f"THE PARAGRAPH (¶ {ordinal} on the page), as it is read aloud:",
            "", speech["text"], ""]
    if found is not None:
        para += [f"Its markdown, {found['file']} line {found['line']} (what "
                 "`proposed` replaces):", "", found["markdown"]]
    else:
        para += ["It is not one block of the file (a tag the audio strips, or "
                 "a list read item by item), so it cannot be changed from "
                 "here: answer in words, or send it to a chat session."]
    parts.append("\n".join(para))
    parts.append(("HIS FOLLOW-UP:" if follow_up else "HIS COMMENT:") + "\n\n" + comment)
    return "\n\n=====\n\n".join(parts)


def _thread_turns(rows: list[dict]) -> list[dict]:
    """The thread's earlier exchanges, as the engines read turns."""
    out = []
    for r in rows:
        d = loads(r["detail"], {})
        said = [f"[{r['outcome']}] {r['answer']}"]
        if d.get("proposed"):
            said.append("Proposed wording:\n" + d["proposed"])
        if d.get("applied"):
            said.append("It was applied as an inline edit.")
        elif (d.get("form") or {}).get("staged"):
            said.append("It was staged as a form for him to rule on.")
        out.append({"message": r["comment"], "reply": {"text": "\n\n".join(said)}})
    return out


def _clean(reply: Any) -> dict:
    from .engines.base import EngineError

    if not isinstance(reply, dict):
        raise EngineError(f"the reply is not an object: {reply!r:.200}")
    outcome = reply.get("outcome")
    if outcome not in OUTCOMES:
        raise EngineError(f"the reply's outcome is {outcome!r}, not one of "
                          f"{', '.join(OUTCOMES)}")
    text = reply.get("text")
    if not isinstance(text, str):
        raise EngineError("the reply's text is not a string")
    proposed = reply.get("proposed")
    if proposed is not None and not isinstance(proposed, str):
        raise EngineError("the reply's proposed is neither a string nor null")
    proposed = (proposed or "").replace("\r\n", "\n").strip("\n")
    if outcome in ("form", "inline") and not proposed.strip():
        outcome = "answer"          # nothing to change with: words only
    if outcome in ("answer", "chat"):
        proposed = ""
    return {"outcome": outcome, "text": plain_words(text.strip()),
            "proposed": proposed,
            "reason": plain_words(str(reply.get("reason") or "").strip()),
            "chat_request": plain_words(str(reply.get("chat_request") or "").strip()),
            "usage": dict(reply.get("usage") or {}),
            "requests": list(reply.get("requests") or []),
            "engine": str(reply.get("engine") or ""),
            "model": str(reply.get("model") or "")}


# ------------------------------------------------------------ the turn

def _prepare(s, db: Database, row: dict) -> dict:
    """Everything one turn is built from, read now."""
    row = {**row, "stem": _stem_now(s, row)}
    chapter, speech = _chapter(s, row["stem"])
    section = next((x for x in speech if x["id"] == row["section_id"]), None)
    if section is None:
        raise LookupError("this paragraph has changed since the comment was "
                          "written; comment on it as it now stands")
    from . import generation as gen

    _c, _sp, found = s._locate(row["stem"], row["section_id"])
    ref = reference.load(s.manuscript)
    plan = reference.plan(ref, chapter["file"])
    earlier = [dict(r) for r in db.all(
        "SELECT * FROM paragraph_comments WHERE thread_id = ? AND id != ? "
        "AND state = 'done' AND created_at <= ? ORDER BY created_at",
        (row["thread_id"], row["id"], row["created_at"]))]
    standing = standing_blocks(db, s.manuscript, chapter["file"], ref, plan)
    ordinal = gen.ordinal_of(chapter, row["section_id"])
    message = _message(s, chapter, section, ordinal, found, row["comment"],
                       follow_up=bool(earlier))
    ref_row = next((loads(r["detail"], {}).get("session_ref")
                    for r in reversed(earlier)
                    if loads(r["detail"], {}).get("session_ref")), None)
    context = {"standing": standing, "turns": _thread_turns(earlier),
               "session_ref": ref_row, "manuscript": s.manuscript["name"],
               "essay": chapter["file"], "workspace": s.workspace,
               "protocol": PROMPT_FILE.read_text(encoding="utf-8"),
               "reply_schema": REPLY_SCHEMA}
    return {"chapter": chapter, "section": section, "found": found, "ref": ref,
            "plan": plan, "ordinal": ordinal, "context": context,
            "message": message,
            "chars": sum(len(b) for b in standing) + len(message)}


def chat_prompt(s, row: dict, prep: dict, request: str,
                applied: dict | None = None) -> str:
    """The ready prompt: what he asked, the file and the paragraph, and the
    source the chapter comes from."""
    chapter, ref = prep["chapter"], prep["ref"]
    lines = [f"I was listening to the manuscript {s.manuscript['name']} on the "
             f"audiobook page: chapter \"{chapter.get('title') or row['stem']}\" "
             f"({_tilde(Path(s.manuscript['path']) / chapter['file'])}), "
             f"paragraph {prep['ordinal']}:", "",
             "> " + prep["section"]["text"].replace("\n", "\n> "), "",
             f"My comment on it: \"{row['comment']}\""]
    if applied:
        lines += ["", "I edited the paragraph on the page. It read:", "",
                  "> " + applied["old"].replace("\n", "\n> "), "", "and now reads:",
                  "", "> " + applied["new"].replace("\n", "\n> ")]
    if request:
        lines += ["", request]
    note = _generated_note(ref)
    source = prep["plan"]["source"]
    if note:
        lines += ["", note + (f" This chapter comes from {_tilde(source.path)}."
                              if source else "")
                  + " Make the change in that source, then generate the "
                  "chapter again; do not edit the chapter file."]
    elif source:
        lines += ["", f"Its reference source is {_tilde(source.path)}."]
    return "\n".join(lines)


def _edit(s, row: dict, proposed: str) -> dict:
    """The inline edit, through the page's own (`Session.edit`). Raises
    LookupError or AudioError when the paragraph cannot be written."""
    from . import generation as gen

    row = {**row, "stem": _stem_now(s, row)}
    chapter, _speech, found = s._locate(row["stem"], row["section_id"])
    if found is None:
        raise LookupError("this paragraph is not one block of the file (a tag "
                          "the audio strips, or a list read item by item): "
                          "edit it in the file")
    from . import forms_page

    # A form still waiting on this paragraph is overtaken by these words;
    # marked before the edit, whose own push then finds it out of the way.
    db = s.db if s.inline else s._thread_db()
    overtaken = ([] if proposed == found["markdown"] else forms_page.supersede(
        db, s.manuscript, found["file"], found["markdown"], ORIGIN))
    try:
        done = s.edit(row["stem"], row["section_id"], proposed)
    except Exception:
        forms_page.unsupersede(db, overtaken)
        raise
    return {"old": found["markdown"], "new": proposed, "file": found["file"],
            "line": found["line"], "changed": bool(done["changed"]),
            "ordinal": gen.ordinal_of(chapter, row["section_id"]),
            "from": row["section_id"]}


def forms_link(s, file: str) -> str:
    return f"#{quote(s.manuscript['name'])}/forms:{quote(file)}"


def _stage(s, db: Database, found: dict, proposed: str, reason: str) -> dict:
    """The change as a form in the file's tab: `{staged, link, why}`. Never
    raises: what stops a form is said in `why`."""
    from . import gdocs

    name = s.manuscript["name"]
    file = found["file"]
    links = gdocs.doc_status(db, s.manuscript)
    entry = links.get(file)
    if not links.get("_master_id"):
        return {"staged": False, "why": "A form needs the manuscript's Google "
                f"Doc, and {name} has none."}
    if not (isinstance(entry, dict) and entry.get("tab_id")):
        return {"staged": False, "why": "A form needs the file's tab in the "
                f"manuscript's Google Doc, and {file} has none yet (Push makes it)."}
    try:
        config, service, docs_service = s._doc_services()
        result = api.stage_revisions(
            db, s.manuscript, file,
            [{"old": found["markdown"], "new": proposed, "note": reason}],
            ORIGIN, service, docs_service, config=config)
    except Exception as err:  # noqa: BLE001 — said in the thread, never lost
        return {"staged": False,
                "why": f"The form could not be made: {plain_words(str(err))}"}
    if result.get("written"):
        return {"staged": True, "why": "", "link": forms_link(s, file),
                "id": result["written"][0].get("id"), "file": file}
    why = (result.get("failed") or [(None, "nothing was staged")])[0][1]
    return {"staged": False, "why": f"The form could not be made: {plain_words(str(why))}"}


def _apply(s, db: Database, row: dict, prep: dict, reply: dict) -> dict:
    """Carry out the agent's outcome; the columns to write on the row."""
    outcome, proposed = reply["outcome"], reply["proposed"]
    found = prep["found"]
    detail: dict[str, Any] = {
        "usage": reply["usage"], "requests": len(reply["requests"]),
        "reference": {"whole": len(prep["plan"]["whole"]),
                      "onRequest": len(prep["plan"]["on_request"])}}
    if outcome in ("form", "inline"):
        detail.update(proposed=proposed, reason=reply["reason"],
                      was=found["markdown"] if found else "")
        if found is not None and proposed == found["markdown"]:
            outcome = "answer"      # the same words: nothing to change
            detail.pop("proposed")
    if outcome == "inline":
        try:
            detail["applied"] = _edit(s, row, proposed)
        except Exception as err:  # noqa: BLE001 — the wording stays in the thread
            outcome = "form"
            detail["form"] = {"staged": False, "why": "The inline edit was not "
                              f"made: {plain_words(str(err))}"}
            detail["canApply"] = found is not None
        else:
            note = _generated_note(prep["ref"])
            if note:
                detail["generatedNote"] = (
                    note + " This edit will be lost when the chapter is "
                    "generated again. To keep it, carry it to the source:")
                detail["chatPrompt"] = chat_prompt(s, row, prep, "Carry this "
                                                   "edit into the source.",
                                                   applied=detail["applied"])
    elif outcome == "form":
        if found is None:
            detail["form"] = {"staged": False, "why": "This paragraph is not "
                              "one block of the file, so the change cannot be "
                              "placed from here: edit it in the file."}
            detail["canApply"] = False
        else:
            detail["form"] = _stage(s, db, found, proposed, reply["reason"])
            detail["canApply"] = not detail["form"]["staged"]
    elif outcome == "chat":
        detail["chatPrompt"] = chat_prompt(s, row, prep, reply["chat_request"])
    return {"state": "done", "outcome": outcome, "answer": reply["text"],
            "detail": detail, "engine": reply["engine"], "model": reply["model"]}


def _work(s, db: Database, comment_id: str) -> None:
    from .engines import base

    def hook(info: dict) -> None:
        db.update("paragraph_comments", comment_id,
                  {"progress": json.dumps(info, ensure_ascii=False)})

    base.set_progress(hook)
    try:
        row = dict(db.one("SELECT * FROM paragraph_comments WHERE id = ?",
                          (comment_id,)))
        prep = _prepare(s, db, row)
        engine = _make_engine(*engine_choice())
        reply = _clean(engine.send(prep["context"], prep["message"]))
        changes = _apply(s, db, row, prep, reply)
        ref = getattr(engine, "session_ref", None)
        if ref:
            changes["detail"]["session_ref"] = ref
        changes["detail"] = json.dumps(changes["detail"], ensure_ascii=False)
        _finish(db, comment_id, {**changes, "error": ""})
    except BaseException as err:  # noqa: BLE001 — every failure is recorded
        detail = str(err) if isinstance(err, (ValueError, LookupError)) or \
            type(err).__module__.startswith("authorlm") else \
            f"{type(err).__name__}: {err}"
        _finish(db, comment_id, {"state": "failed", "error": plain_words(detail)})
    finally:
        base.set_progress(None)
        _LIVE.pop(comment_id, None)


def _finish(db: Database, comment_id: str, changes: dict) -> None:
    with db.transaction():
        row = db.one("SELECT state FROM paragraph_comments WHERE id = ?",
                     (comment_id,))
        if row is not None and row["state"] == "running":
            db.update("paragraph_comments", comment_id,
                      {**changes, "finished_at": now_iso()})


def _start(s, db: Database, comment_id: str) -> None:
    """Run the comment's turn: on a thread of its own, with its own
    connection; in the caller for an inline session (tests)."""
    if s.inline:
        _LIVE[comment_id] = threading.current_thread()
        _work(s, db, comment_id)
        return

    def run() -> None:
        _work(s, s._thread_db(), comment_id)

    thread = threading.Thread(target=run, name=f"paragraph-comment-{comment_id}",
                              daemon=True)
    _LIVE[comment_id] = thread
    thread.start()


def wait(comment_id: str, timeout: float | None = None) -> None:
    """Wait for a comment's turn in this process to end (tests)."""
    thread = _LIVE.get(comment_id)
    if thread is not None and thread is not threading.current_thread():
        thread.join(timeout)


# ------------------------------------------------------------ the page

def _orphaned(row: dict) -> bool:
    from .workflow.jobs import _pid_alive

    owner = row.get("owner") or ""
    if owner == OWNER:
        return row["id"] not in _LIVE
    try:
        return not _pid_alive(int(owner.split(":", 1)[0]))
    except ValueError:
        return True


def _reap(db: Database, rows: list[dict]) -> None:
    for row in rows:
        if row["state"] == "running" and _orphaned(row):
            at = now_iso()
            db.update("paragraph_comments", row["id"],
                      {"state": "failed", "finished_at": at, "error": INTERRUPTED})
            row.update(state="failed", finished_at=at, error=INTERRUPTED)


def _elapsed(start: str, end: str | None) -> float:
    try:
        a = datetime.fromisoformat(start.replace("Z", "+00:00"))
        b = (datetime.fromisoformat(end.replace("Z", "+00:00")) if end
             else datetime.now(timezone.utc))
        return round(max(0.0, (b - a).total_seconds()), 1)
    except (ValueError, AttributeError):
        return 0.0


def _item(row: dict) -> dict:
    d = loads(row["detail"], {})
    form = d.get("form") or {}
    applied = d.get("applied")
    return {"id": row["id"], "comment": row["comment"], "state": row["state"],
            "at": row["created_at"], "finishedAt": row["finished_at"],
            "elapsed": _elapsed(row["started_at"], row["finished_at"]),
            "progress": loads(row["progress"], {}) if row["state"] == "running" else {},
            "error": row["error"],
            "interrupted": row["state"] == "failed" and row["error"] == INTERRUPTED,
            "outcome": row["outcome"], "answer": row["answer"],
            "proposed": d.get("proposed") or "", "was": d.get("was") or "",
            "reason": d.get("reason") or "",
            "formStaged": bool(form.get("staged")), "formLink": form.get("link") or "",
            "formFile": form.get("file") or "", "formWhy": form.get("why") or "",
            "canApply": bool(d.get("canApply")) and not applied,
            "applied": ({"old": applied["old"], "new": applied["new"]}
                        if applied else None),
            "generatedNote": d.get("generatedNote") or "",
            "chatPrompt": d.get("chatPrompt") or "",
            "engine": row["engine"], "model": row["model"]}


def _rows(db: Database, s, file: str) -> list[dict]:
    rows = [dict(r) for r in db.all(
        "SELECT * FROM paragraph_comments WHERE manuscript_id = ? AND file = ? "
        "ORDER BY created_at", (s.manuscript["id"], file))]
    _reap(db, rows)
    return rows


def _anchor(db: Database, rows: list[dict], speech: list[dict]) -> tuple[str | None, str]:
    """Where a thread's paragraph is now: (section id or None, how it was
    found: "id", "text", "place" or "earlier"). A thread found by text or
    by place is moved to the paragraph found (every row of it)."""
    section_id, text = rows[-1]["section_id"], rows[-1]["paragraph_text"]
    ids = {x["id"]: x for x in speech}
    if section_id in ids:
        return section_id, "id"
    how = "text"
    hit = next((x for x in speech if x["text"] == text), None)
    if hit is None:
        how = "place"
        for r in reversed(rows):
            applied = loads(r["detail"], {}).get("applied") or {}
            n = applied.get("ordinal")
            if applied.get("from") == section_id and isinstance(n, int) \
                    and 0 < n <= len(speech):
                hit = speech[n - 1]
                break
    if hit is None:
        return None, "earlier"
    with db.transaction():
        for r in rows:
            db.update("paragraph_comments", r["id"],
                      {"section_id": hit["id"], "paragraph_text": hit["text"]})
            r.update(section_id=hit["id"], paragraph_text=hit["text"])
    return hit["id"], how


def _dismissed(rows: list[dict]) -> str | None:
    """When the thread was dismissed, or None: every row of a dismissed
    thread carries the time."""
    return rows[0].get("dismissed_at") or None


def _open_forms(db: Database, rows: list[dict]) -> list[tuple[dict, dict]]:
    """The forms this thread staged that still wait on Merge forms, each
    with the comment's row it came from: [(row, doc_threads row)]. One
    overtaken by an inline edit no longer waits."""
    from . import forms_page

    out = []
    for r in rows:
        form = loads(r["detail"], {}).get("form") or {}
        if form.get("staged") and form.get("id"):
            hit = db.one("SELECT * FROM doc_threads WHERE id = ?", (form["id"],))
            if hit is not None and hit["state"] == "written" \
                    and not forms_page.is_superseded(dict(hit)):
                out.append((r, dict(hit)))
    return out


def _form_waiting(db: Database, rows: list[dict]) -> bool:
    """Whether a form this thread staged still waits on Merge forms."""
    return bool(_open_forms(db, rows))


def _thread_rows(s, db: Database, thread_id: str) -> list[dict]:
    rows = [dict(r) for r in db.all(
        "SELECT * FROM paragraph_comments WHERE thread_id = ? AND "
        "manuscript_id = ? ORDER BY created_at", (thread_id, s.manuscript["id"]))]
    if not rows:
        raise LookupError("no such thread")
    _reap(db, rows)
    return rows


FORM_STAYS = ("This thread's form is still waiting on the Merge forms page; "
              "it stays there.")


def dismiss(s, db: Database, thread_id: str) -> dict:
    """Hide a thread (owner, 2026-12-16: "add a way to dismiss a thread").
    Nothing is deleted and nothing is undone: an inline edit stays made, a
    staged form stays on Merge forms (said in `note`). A thread whose
    answer is on its way waits until it has finished or was interrupted."""
    rows = _thread_rows(s, db, thread_id)
    if any(r["state"] == "running" for r in rows):
        raise ValueError("the agent is still answering this thread; dismiss "
                         "it when the answer is here")
    waiting = _form_waiting(db, rows)
    at = _dismissed(rows) or now_iso()
    for r in rows:
        if not r.get("dismissed_at"):
            db.update("paragraph_comments", r["id"], {"dismissed_at": at})
    return {"thread": thread_id, "dismissedAt": at, "formWaiting": waiting,
            "note": FORM_STAYS if waiting else ""}


LGTM_CUT_OFF = ("the server stopped before the merge finished. The form is "
                "still accepted: press LGTM again to merge it")


def _set_lgtm(db: Database, row: dict, state: str, why: str = "",
              ruled: str = "") -> None:
    """`ruled` is when LGTM made the form's ruling, which tells it from one
    the author made on Merge forms since."""
    detail = loads(row["detail"], {})
    ruled = ruled or (detail.get("lgtm") or {}).get("ruled") or ""
    detail["lgtm"] = {"state": state, "why": plain_words(why), "owner": OWNER,
                      "ruled": ruled}
    row["detail"] = json.dumps(detail, ensure_ascii=False)
    db.update("paragraph_comments", row["id"], {"detail": row["detail"]})


def _show_again(db: Database, rows: list[dict]) -> None:
    for r in rows:
        if r.get("dismissed_at"):
            db.update("paragraph_comments", r["id"], {"dismissed_at": None})
            r["dismissed_at"] = None


def _newer_wording(rows: list[dict], row: dict) -> str:
    """The last rewrite of the paragraph `row`'s form replaces that a later
    answer in the thread proposed and could not stage; "" when the form's
    own wording is the newest."""
    was = loads(row["detail"], {}).get("was")
    newest = ""
    for later in rows[[r["id"] for r in rows].index(row["id"]) + 1:]:
        detail = loads(later["detail"], {})
        if (later["outcome"] == "form" and detail.get("proposed")
                and detail.get("was") == was
                and not (detail.get("form") or {}).get("staged")):
            newest = detail["proposed"]
    return newest


def lgtm(s, db: Database, thread_id: str) -> dict:
    """Accept the thread's form and close the thread at once (owner,
    2026-12-27: "a button in addition to dismiss, say LGTM, which accepts
    the merge form and closes the comment at the same time"). The ruling is
    on the wording the thread shows: a form reworded in the Doc since stops
    the merge, which shows the thread again."""
    from . import forms_page

    rows = _thread_rows(s, db, thread_id)
    if any(r["state"] == "running" for r in rows):
        raise ValueError("the agent is still answering this thread; accept "
                         "its change when the answer is here")
    waiting = _open_forms(db, rows)
    if not waiting:
        raise ValueError("this thread has no form waiting; it was already "
                         "settled on the Merge forms page")
    own: dict[str, bool] = {}
    for row, form in waiting:
        held = forms_page.ruling_of(form)
        mark = loads(row["detail"], {}).get("lgtm") or {}
        # One an earlier LGTM left when its merge stopped is made again;
        # one made on Merge forms stands.
        own[form["id"]] = not held or held.get("at") == mark.get("ruled")
        if "\n" in _newer_wording(rows, row):
            raise ValueError("the newest wording has line breaks, which would "
                             "split the paragraph; put it in with Edit on the "
                             "Merge forms page")
        if held and not own[form["id"]] and held.get("verdict") != "accept":
            raise ValueError("you already ruled on this form on the Merge forms "
                             "page; merge it there, or take that ruling back first")
    at = _dismissed(rows) or now_iso()
    with db.transaction():
        for row, form in waiting:
            newer = _newer_wording(rows, row)
            ruled = ""
            if own[form["id"]]:
                forms_page.decide(
                    db, s.manuscript, form["id"], "edit" if newer else "accept",
                    form.get("proposed_new") or "", text=newer or None)
                ruled = forms_page.ruling_of(dict(db.one(
                    "SELECT * FROM doc_threads WHERE id = ?",
                    (form["id"],))))["at"]
            elif newer:
                raise ValueError("you already accepted this form on the Merge "
                                 "forms page, and a newer wording came after; "
                                 "take that ruling back first, or merge it there")
            _set_lgtm(db, row, "merging", ruled=ruled)
        for r in rows:
            db.update("paragraph_comments", r["id"], {"dismissed_at": at})
    for file in dict.fromkeys(form["file"] for _row, form in waiting):
        _merge(s, db, thread_id, file)
    return {"thread": thread_id, "dismissedAt": at}


def _merge(s, db: Database, thread_id: str, file: str) -> None:
    """The file's merge on Merge forms' own queue, its outcome written on
    the thread; in the caller for an inline session (tests)."""
    from . import forms_page

    if s.inline:
        config, service, docs_service = s._doc_services()
        _settle_lgtm(s, db, thread_id, file, forms_page.merge(
            db, s.manuscript, file, service, docs_service, config))
        return
    forms_page.enqueue(
        (s.workspace, s.manuscript["name"]), file, forms_page.merge_call(s),
        after=lambda result: _settle_lgtm(s, s._thread_db(), thread_id, file,
                                          result))


def _settle_lgtm(s, db: Database, thread_id: str, file: str, result: dict) -> None:
    rows = _thread_rows(s, db, thread_id)
    still = {r["id"] for r, form in _open_forms(db, rows) if form["file"] == file}
    landed = False
    for r in rows:
        mark = loads(r["detail"], {}).get("lgtm") or {}
        form = loads(r["detail"], {}).get("form") or {}
        if mark.get("state") != "merging" or form.get("file") != file:
            continue
        if r["id"] not in still:
            _set_lgtm(db, r, "landed")
            landed = True
        elif result.get("stopped") == "undecided":
            _set_lgtm(db, r, "held")
        else:
            _set_lgtm(db, r, "stopped", result.get("message") or
                      "the merge ended without landing it")
            _show_again(db, rows)
    if landed:      # the card shows the new words at once, as after an edit
        s.enqueue("refresh", stem=_stem_now(s, rows[-1]))


def _lgtm_now(db: Database, rows: list[dict]) -> dict | None:
    """What became of the thread's LGTM: {state, why}, or None. A form
    merged since (from the Merge forms page, or with a later LGTM) has
    landed; a merge a gone server was running shows the thread again."""
    marked = [(r, loads(r["detail"], {}).get("lgtm")) for r in rows]
    marked = [(r, m) for r, m in marked if m]
    if not marked:
        return None
    still = {r["id"] for r, _form in _open_forms(db, rows)}
    row, mark = next(((r, m) for r, m in reversed(marked) if r["id"] in still),
                     marked[-1])
    if row["id"] not in still:
        return {"state": "landed", "why": ""}
    if mark["state"] == "merging" and mark.get("owner") != OWNER:
        _set_lgtm(db, row, "stopped", LGTM_CUT_OFF)
        _show_again(db, rows)
        return {"state": "stopped", "why": LGTM_CUT_OFF}
    return {"state": mark["state"], "why": mark.get("why") or ""}


def restore(s, db: Database, thread_id: str) -> dict:
    """Bring a dismissed thread back where it was."""
    for r in _thread_rows(s, db, thread_id):
        if r.get("dismissed_at"):
            db.update("paragraph_comments", r["id"], {"dismissed_at": None})
    return {"thread": thread_id, "dismissedAt": None}


def threads(s, db: Database, stem: str) -> dict:
    """The chapter's threads as the page paints them, oldest first: each
    `{id, sectionId (None: on an earlier wording), found, paragraphText,
    dismissedAt (None: shown), formWaiting, lgtm (None, or {state, why}),
    items}`; how many are `merging`; and the engine a new comment would run on."""
    chapter, speech = _chapter(s, stem)
    by_thread: dict[str, list[dict]] = {}
    for row in _rows(db, s, chapter["file"]):
        by_thread.setdefault(row["thread_id"], []).append(row)
    out = []
    for thread_id, rows in by_thread.items():
        section_id, how = _anchor(db, rows, speech)
        accepted = _lgtm_now(db, rows)      # may show the thread again
        out.append({"id": thread_id, "sectionId": section_id, "found": how,
                    "paragraphText": rows[-1]["paragraph_text"],
                    "dismissedAt": _dismissed(rows),
                    "formWaiting": _form_waiting(db, rows),
                    "lgtm": accepted,
                    "items": [_item(r) for r in rows]})
    name, _model = engine_choice()
    ref = reference.load(s.manuscript)
    return {"stem": stem, "threads": out,
            "running": sum(1 for t in out for i in t["items"]
                           if i["state"] == "running"),
            "merging": sum(1 for t in out
                           if (t["lgtm"] or {}).get("state") == "merging"),
            "engine": {"name": name, "billed": name in BILLED},
            "generated": _generated_note(ref),
            "referenceProblems": list(ref.problems)}


def post(s, db: Database, stem: str, section_id: str, text: str,
         thread_id: str | None = None, confirmed: bool = False) -> dict:
    """Record a comment on a paragraph and start the agent's turn. On a
    billed engine, nothing is recorded or run until `confirmed`: the answer
    is `{needsConfirm: True, estimate}`."""
    text = (text or "").strip()
    if not text:
        raise ValueError("write a comment or a question first")
    chapter, speech = _chapter(s, stem)
    section = next((x for x in speech if x["id"] == section_id), None)
    if section is None:
        raise LookupError("this paragraph has changed: reload the chapter and "
                          "comment on it as it now stands")
    if thread_id:
        first = db.one("SELECT id, dismissed_at FROM paragraph_comments WHERE thread_id = ? "
                       "AND manuscript_id = ? AND file = ? LIMIT 1",
                       (thread_id, s.manuscript["id"], chapter["file"]))
        if first is None:
            raise LookupError("that thread is not on this chapter")
        if first["dismissed_at"]:
            raise ValueError("this thread is dismissed; restore it to add to it")
        live = db.one("SELECT id FROM paragraph_comments WHERE thread_id = ? "
                      "AND state = 'running'", (thread_id,))
        if live is not None and not _orphaned(dict(db.one(
                "SELECT * FROM paragraph_comments WHERE id = ?", (live["id"],)))):
            raise ValueError("the agent is still answering this thread; add "
                             "to it when the answer is here")
    engine, model = engine_choice()
    base = ko_fields("pc")
    row = {**base, "manuscript_id": s.manuscript["id"], "file": chapter["file"],
           "stem": stem, "thread_id": thread_id or base["id"],
           "section_id": section_id, "paragraph_text": section["text"],
           "comment": text, "state": "running", "engine": engine, "model": model,
           "owner": OWNER, "started_at": now_iso(), "finished_at": None}
    if engine in BILLED and not confirmed:
        prep = _prepare(s, db, row)
        return {"needsConfirm": True,
                "estimate": estimate(engine, model, prep["chars"])}
    _LIVE[row["id"]] = threading.current_thread()   # before the row: never reaped
    db.insert("paragraph_comments", row)
    _start(s, db, row["id"])
    return {"id": row["id"], "thread": row["thread_id"]}


def retry(s, db: Database, comment_id: str) -> dict:
    """Send a failed (or interrupted) comment again, on the same row."""
    row = db.one("SELECT * FROM paragraph_comments WHERE id = ? AND "
                 "manuscript_id = ?", (comment_id, s.manuscript["id"]))
    if row is None:
        raise LookupError("no such comment")
    row = dict(row)
    _reap(db, [row])
    if row["state"] != "failed":
        raise ValueError("only a comment whose answer failed can be sent again")
    _LIVE[comment_id] = threading.current_thread()
    db.update("paragraph_comments", comment_id, {
        "state": "running", "error": "", "progress": "{}", "owner": OWNER,
        "started_at": now_iso(), "finished_at": None})
    _start(s, db, comment_id)
    return {"id": comment_id, "thread": row["thread_id"]}


def apply_inline(s, db: Database, comment_id: str) -> dict:
    """"Apply as an inline edit": the wording the agent proposed, where no
    form could be made, written through the page's own edit. No model call."""
    row = db.one("SELECT * FROM paragraph_comments WHERE id = ? AND "
                 "manuscript_id = ?", (comment_id, s.manuscript["id"]))
    if row is None:
        raise LookupError("no such comment")
    row = dict(row)
    detail = loads(row["detail"], {})
    if row["state"] != "done" or not detail.get("canApply") \
            or detail.get("applied") or not detail.get("proposed"):
        raise ValueError("this answer has no wording waiting to be applied")
    row = {**dict(row), "stem": _stem_now(s, dict(row))}
    chapter, speech = _chapter(s, row["stem"])
    section = next((x for x in speech if x["id"] == row["section_id"]), None)
    if section is None:
        raise LookupError("the paragraph has changed since this was proposed; "
                          "comment on it as it now stands")
    from . import generation as gen

    applied = _edit(s, row, detail["proposed"])
    detail.update(applied=applied, canApply=False)
    ref = reference.load(s.manuscript)
    note = _generated_note(ref)
    if note:
        prep = {"chapter": chapter, "section": section, "ref": ref,
                "ordinal": gen.ordinal_of(chapter, row["section_id"]),
                "plan": reference.plan(ref, chapter["file"])}
        detail["generatedNote"] = (note + " This edit will be lost when the "
                                   "chapter is generated again. To keep it, "
                                   "carry it to the source:")
        detail["chatPrompt"] = chat_prompt(s, row, prep, "Carry this edit into "
                                           "the source.", applied=applied)
    db.update("paragraph_comments", comment_id,
              {"detail": json.dumps(detail, ensure_ascii=False)})
    return {"id": comment_id, "thread": row["thread_id"],
            "changed": applied["changed"]}


def dispatch(s, method: str, params: dict[str, Any]) -> dict:
    """The page's comment methods, on the caller's own connection."""
    db = s.db if s.inline else s._thread_db()
    if method == "comments":
        return threads(s, db, params["stem"])
    if method == "comment":
        return post(s, db, params["stem"], params["id"],
                    str(params.get("text") or ""),
                    thread_id=params.get("thread") or None,
                    confirmed=bool(params.get("confirmed")))
    if method == "commentRetry":
        return retry(s, db, str(params.get("comment") or ""))
    if method == "commentApply":
        return apply_inline(s, db, str(params.get("comment") or ""))
    if method == "commentDismiss":
        return dismiss(s, db, str(params.get("thread") or ""))
    if method == "commentLgtm":
        return lgtm(s, db, str(params.get("thread") or ""))
    if method == "commentRestore":
        return restore(s, db, str(params.get("thread") or ""))
    raise ValueError(f"unknown comment method {method!r}")
