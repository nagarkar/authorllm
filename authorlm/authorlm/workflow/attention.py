"""Open workflows the author must not forget, and the brief check.

An instance at construction or later holds the author's rulings in its own
record; they reach the essay file and its Doc tab only when they land
(`landing`). Until then the file and the tab show the essay without them,
and every other road (a filter run, `doc diff`, a pull, an export) works on
that text. Decided by the owner, 2026-12-11, after a workflow on The Old Map
sat at construction while filters ran and `doc diff` said "unchanged":

- **The reminder.** "In cases where I forget that there is a workflow and
  you don't remind me, that is the real problem." Every open instance is
  named by the doc verbs (list, diff, push, pull), by `authorlm status` and
  by the retired roads' entry points (`notes`), with its step and what has
  not landed; finishing it or closing it (`workflow archive`) is the
  author's explicit decision, which the skill asks for.
- **No harm when rulings still land.** "When something has changed in the
  document and the workflow is able to, after pulling, still apply the
  changes from the workflow, no harm, no foul": a changed file is a note;
  only a ruling whose original is gone (`needs-owner`) is a warning.
- **The brief check.** "It's better to always ask and to update the brief
  as a least thing you can do." Whenever the essay has changed since the
  workflow last saw it, the next model turn stops (`check`, raised from
  `core.ask` as `BriefCheckDue`) until the brief is updated
  (`core.set_brief`), or the instance is closed or started over. Rulings
  already made stay as they are.

What the workflow has seen is a `story-seen` decision holding a digest of
the essay file: recorded at the first model turn that finds none, when the
brief is changed, and after a landing that wrote onto the text the
workflow had last seen (a landing over the author's edits records nothing,
so those edits still bring the check). An instance from before these
records counts its base text (the essay when construction began) as seen.
The digest is taken after normalizing whitespace, quote marks, dashes and
thematic breaks (`***` and `---`), so the Doc round trip alone never brings
the check.

Never imports: cli, api, workflow_page.
"""

from __future__ import annotations

import hashlib
import json
import re

from ..db import Database
from . import core, edits

_BREAK = re.compile(r"^[ \t]*(?:[*_-][ \t]*){3,}$", re.M)


class BriefCheckDue(ValueError):
    """The essay changed since the workflow last saw it: the brief is
    updated before the next model turn."""


def digest(text: str | None) -> str:
    flat = _BREAK.sub("---", text or "")
    return hashlib.sha256(edits.norm(flat).encode()).hexdigest()[:16]


def _seen(db: Database, instance: dict) -> dict | None:
    """The last `story-seen` record: {sha, why, at}, else the base text's
    digest for an instance from before the records, else None."""
    row = db.one("SELECT detail, created_at FROM workflow_decisions WHERE "
                 "instance_id = ? AND kind = 'story-seen' ORDER BY "
                 "created_at DESC, rowid DESC LIMIT 1", (instance["id"],))
    if row:
        d = json.loads(row["detail"] or "{}")
        return {"sha": d.get("sha", ""), "why": d.get("why", ""),
                "at": row["created_at"]}
    if instance.get("base_text") is not None:
        return {"sha": digest(instance["base_text"]),
                "why": "construction began", "at": instance.get("created_at", "")}
    return None


def mark_seen(db: Database, manuscript: dict, instance: dict, why: str) -> None:
    """Record the essay file as the workflow now knows it."""
    sha = digest(core.file_text(manuscript, instance["file"]))
    core._record_decision(db, instance, "story-seen",
                          detail={"sha": sha, "why": why,
                                  "step": instance["step"]})


def changed_since_seen(db: Database, manuscript: dict, instance: dict) -> dict | None:
    """The `_seen` record when the file differs from it, else None."""
    seen = _seen(db, instance)
    if seen is None:
        return None
    if digest(core.file_text(manuscript, instance["file"])) == seen["sha"]:
        return None
    return seen


def check(db: Database, manuscript: dict, instance: dict) -> str | None:
    """Why the next model turn waits for the brief, or None."""
    if instance["step"] == "done":
        return None
    seen = changed_since_seen(db, manuscript, instance)
    if seen is None:
        return None
    when = (seen["at"] or "")[:16].replace("T", " ")
    return (f"{instance['file']} has changed since this workflow last saw it "
            f"({seen['why']}, {when} UTC). Before the next model turn, talk "
            "with the author about whether the brief still holds and update "
            f"it: authorlm workflow brief {instance['id']} --set \"…\" (or "
            "Edit on the brief card). Or close the workflow: authorlm "
            f"workflow archive {instance['id']} --reason \"…\"; or start "
            "over: workflow restart. Rulings already made stay as they are.")


def before_turn(db: Database, manuscript: dict, instance: dict, *,
                fresh: bool = False) -> None:
    """Called by `core.ask` before every model turn: raise BriefCheckDue
    when the check is due; record the first sight of the essay when there
    is none (not for a `fresh` turn, which writes nothing)."""
    msg = check(db, manuscript, instance)
    if msg:
        raise BriefCheckDue(msg)
    if not fresh and _seen(db, instance) is None:
        mark_seen(db, manuscript, instance, "first model turn")


def _open(db: Database, manuscript: dict) -> list[dict]:
    return [i for i in core.instances(db, manuscript) if i["step"] != "done"]


def _matches(file: str, names: list[str] | None) -> bool:
    if not names:
        return True
    stem = file[:-3] if file.endswith(".md") else file
    return any(n and (n in file or n == stem) for n in names)


def notes(db: Database, manuscript: dict, names: list[str] | None = None) -> list[str]:
    """One line per open instance (of the essays named, or all): its step,
    when it was last touched, what has not landed, and whether the brief
    check is due. Empty when there is none."""
    from . import landing

    out = []
    for inst in _open(db, manuscript):
        if not _matches(inst["file"], names):
            continue
        touched = (inst.get("updated_at") or inst.get("created_at") or "")[:10]
        has_turns = core._has_turns(db, inst)
        parts = [f"{inst['file']}: workflow {inst['kind']} #{inst['number']} "
                 f"({inst['id']}) is open at {inst['step']}, last touched "
                 f"{touched}" + ("" if has_turns else ", no model turn yet")]
        try:
            st = landing.status(db, manuscript, inst)
        except Exception as err:  # a note must never stop the verb
            st = None
            parts.append(f"landing status unreadable: {err}")
        if st:
            if st["waiting"]:
                parts.append(f"{st['waiting']} ruling(s) not yet in the file "
                             "or its Doc tab")
            if st["needs_owner"]:
                parts.append(f"WARNING: {len(st['needs_owner'])} ruling(s) can "
                             "no longer land (their original text is gone)")
        if check(db, manuscript, inst):
            parts.append("the essay changed since the workflow last saw it: "
                         "the brief check is due before its next model turn")
        out.append("; ".join(parts) + ".")
    if out:
        out.append("Finish each workflow, or close it with `authorlm workflow "
                   "archive <id> --reason \"…\"`: the author decides.")
    return out
