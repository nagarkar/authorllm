"""Open workflows named wherever the essay is touched, and the brief check
(workflow/attention.py).

Source: the owner, 2026-12-11, after a workflow on The Old Map sat at
construction while filters ran and `doc diff` said "unchanged": "In cases
where I forget that there is a workflow and you don't remind me, that is the
real problem", and on the brief: "it's better to always ask and to update
the brief as a least thing you can do."

These checks pin: the first model turn records what the workflow has seen;
a changed essay stops the next model turn until the brief is updated (an
unchanged brief does not clear it); whitespace and `***`/`---` alone never
bring the check; a landing onto the seen text moves what was seen, one over
the author's edits does not; the notes name each open instance, what has
not landed and whether the check is due, and leave archived ones out; the
doc verbs, `status`, `workflow status` and `workflow show` print them; the
page view carries the check and the brief card shows it.

Hermetic: a temp workspace, fake engines and a fake Doc road; no network.
Run: python3 tests/test_workflow_attention.py
"""
from __future__ import annotations

import contextlib
import io
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_workflow_landing as tl  # noqa: E402  (the fake Doc road)
import test_workflow_page as tp  # noqa: E402,F401  (registers the fake engine)
from test_workflow_page import ONE, call, raises, world  # noqa: E402

from authorlm import workflow_page  # noqa: E402
from authorlm.cli import main as cli_main  # noqa: E402
from authorlm.workflow import attention  # noqa: E402

PASSED = 0
WEB = Path(__file__).resolve().parents[1] / "web" / "audiobook" / "src"


def check(label: str, cond: bool, detail: object = "") -> None:
    global PASSED
    print(f"  [{'ok' if cond else 'FAIL'}] {label}"
          + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        raise AssertionError(label)
    PASSED += 1


def cli(ws: str, *argv: str) -> str:
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        try:
            cli_main(["--workspace", ws, "-m", "MS", *argv])
        except SystemExit:
            pass
    return buf.getvalue()


def _notes(ws: str, names=None) -> list[str]:
    from types import SimpleNamespace

    from authorlm.cli import _open_db

    db = _open_db(SimpleNamespace(workspace=ws))
    ms = dict(db.one("SELECT * FROM manuscripts WHERE name = 'MS'"))
    return attention.notes(db, ms, names)


def _seen(ws: str, iid: str) -> list[dict]:
    v = call(ws, "instance", id=iid)
    return [d for d in v["decisions"] if d["kind"] == "story-seen"]


def test_brief_check_stops_the_next_turn() -> None:
    with world() as (ws, root):
        iid = call(ws, "start", essay="one", kind="refine", brief="tighten it")["id"]
        call(ws, "advance", id=iid)
        call(ws, "letter", id=iid)
        seen = _seen(ws, iid)
        check("the first model turn records what the workflow has seen",
              len(seen) == 1 and seen[0]["detail"]["why"] == "first model turn", seen)
        call(ws, "letter", id=iid)
        check("an unchanged essay lets the next turn run and records nothing more",
              len(_seen(ws, iid)) == 1)
        # Whitespace and the Doc's thematic-break spelling alone are no change.
        (root / "one.md").write_text(ONE + "\n***\n")
        call(ws, "brief", id=iid, brief="tighten it.")
        (root / "one.md").write_text(ONE.replace("\n\n", "\n\n\n", 1) + "\n---\n")
        check("spacing and `***` written back as `---` are no change",
              call(ws, "instance", id=iid)["brief_check"] is None)
        (root / "one.md").write_text(ONE + "\nA new paragraph the author wrote.\n")
        v = call(ws, "instance", id=iid)
        check("the page view carries the check once the essay changed",
              v["brief_check"] and "has changed since this workflow last saw it"
              in v["brief_check"], v["brief_check"])
        err = raises(lambda: call(ws, "letter_reply", id=iid, text="and F2?"),
                     "has changed since this workflow last saw it")
        check("the next model turn stops and says how to go on",
              f"workflow brief {iid} --set" in err and "archive" in err, err)
        raises(lambda: call(ws, "brief", id=iid, brief="tighten it."), "unchanged")
        check("an unchanged brief does not clear it",
              call(ws, "instance", id=iid)["brief_check"])
        v = call(ws, "brief", id=iid, brief="tighten it; keep the new paragraph")
        check("updating the brief clears it", v["brief_check"] is None, v["brief_check"])
        check("and records what the workflow now has seen",
              _seen(ws, iid)[-1]["detail"]["why"] == "brief updated")
        v = call(ws, "letter_reply", id=iid, text="and F2?")
        check("the turn runs once the brief is updated",
              v["letter"]["discussion"][-1]["author"] == "and F2?")


def test_landing_moves_what_was_seen() -> None:
    tl.reset_road()
    with world() as (ws, root):
        iid = tl._to_construction(ws)
        call(ws, "propose", id=iid)
        call(ws, "act", id=iid, label="p1", action="accept")
        call(ws, "propose", id=iid)
        call(ws, "act", id=iid, label="p2", action="edit", text="My second.")
        call(ws, "propose", id=iid)  # p3 passes
        call(ws, "advance", id=iid)
        check("the rulings landed", "A tightened paragraph." in (root / "one.md").read_text())
        check("a landing onto the text the workflow saw is no change to it",
              call(ws, "instance", id=iid)["brief_check"] is None)
        check("it is recorded as seen after the landing",
              _seen(ws, iid)[-1]["detail"]["why"] == "landing")
    tl.reset_road()
    with world() as (ws, root):
        iid = tl._to_construction(ws)
        call(ws, "propose", id=iid)
        call(ws, "act", id=iid, label="p1", action="accept")
        (root / "one.md").write_text(ONE.replace("The third paragraph.",
                                                 "The third, by hand."))
        call(ws, "land", id=iid)
        check("a landing over the author's edits leaves the check due",
              call(ws, "instance", id=iid)["brief_check"])


def test_notes_and_verbs() -> None:
    tl.reset_road()
    with world() as (ws, root):
        check("no open workflow, no notes", _notes(ws) == [])
        iid = tl._to_construction(ws)
        call(ws, "propose", id=iid)
        call(ws, "act", id=iid, label="p1", action="accept")
        lines = _notes(ws)
        check("an open instance is named with its step and what has not landed",
              len(lines) == 2 and f"({iid}) is open at construction" in lines[0]
              and "1 ruling(s) not yet in the file or its Doc tab" in lines[0], lines)
        check("and the author is asked to finish it or close it",
              "the author decides" in lines[-1], lines)
        check("names filter the notes", _notes(ws, ["two"]) == []
              and len(_notes(ws, ["one"])) == 2)
        (root / "one.md").write_text(ONE.replace("The first paragraph.", "Gone."))
        lines = _notes(ws)
        check("a changed essay says the brief check is due",
              "the brief check is due" in lines[0], lines)
        out = cli(ws, "status")
        check("`authorlm status` names it", "Open workflows:" in out and iid in out, out)
        out = cli(ws, "doc", "list")
        check("`doc list` names it", "Open workflows:" in out and iid in out, out)
        out = cli(ws, "doc", "diff", "one")
        check("`doc diff <file>` names it", iid in out, out)
        out = cli(ws, "doc", "diff", "two")
        check("but not for another essay", iid not in out, out)
        out = cli(ws, "workflow", "status", "one")
        check("`workflow status` shows the check", "brief check due:" in out, out)
        out = cli(ws, "workflow", "show", iid)
        check("`workflow show` shows the check", "brief check due:" in out, out)
        call(ws, "archive", id=iid, reason="closing it")
        check("an archived instance is no longer named", _notes(ws) == [])


def test_page_shows_the_check() -> None:
    src = (WEB / "Workflows.tsx").read_text()
    check("the view type carries brief_check", "brief_check?: string | null" in src)
    check("the brief card says the story changed and does not fold",
          "The story has changed since this workflow last saw it" in src
          and "!!inst.brief && !due" in src)
    check("the page module adds the check to the view",
          '"brief_check": attention.check(' in Path(workflow_page.__file__).read_text())


def test_turn_end_pings() -> None:
    """The owner, 2026-12-11: "a little ping or something like that so I
    know to go back to the tab and continue" (web/audiobook/src/ping.ts)."""
    src = (WEB / "Workflows.tsx").read_text()
    ping = (WEB / "ping.ts").read_text()
    app = (WEB / "App.tsx").read_text()
    check("the page pings when its running job gives way to a done or failed one",
          "lastJob.current" in src and "ping(job?.id !== was.id" in src)
    # The owner, 2026-12-11: "I haven't heard any chimes on this page so far."
    check("a unit drafted ahead pings when it becomes ready while nothing "
          "waits for the author",
          "lastAhead.current" in src and 'a?.state === "ready" && a.id === was.id && waitingOnIt' in src)
    check("on an iPhone the chime plays as playback, which the silent switch "
          "does not mute; the menu has a Test",
          "playbackFor(CHIME_MS)" in ping and "export function testPing" in ping
          and "onClick={testPing}" in src)
    check("the ping chimes, marks the tab title and notifies when chosen",
          "function chime" in ping and "function markTitle" in ping
          and "new Notification(" in ping)
    check("the choice is kept in browser storage, sound by default",
          'PING_KEY = "authorlm.wf.ping"' in ping and 'return m === "off" || m === "notify" ? m : "sound"' in ping)
    check("the settings menu offers it on the Workflows page",
          "Ping when ready" in app and "<WorkflowPingPicker />" in app)


def main() -> None:
    for t in (test_brief_check_stops_the_next_turn, test_landing_moves_what_was_seen,
              test_notes_and_verbs, test_page_shows_the_check, test_turn_end_pings):
        print(t.__name__)
        t()
    print(f"{PASSED} checks passed")


if __name__ == "__main__":
    main()
