"""A filter-step turn made fast: changes only, lighter thinking, a fresh
session.

The owner's instance of 2026-11-28 took ~50 s a section at the filters:
~30 s of thinking, ~15 s writing the whole section back, over a resumed
195k-token session that carried the letter, construction and the wrap-up.
These checks pin the three answers:

- the filter turn asks for its changes only (`changes`, never the unit
  whole), each change's line in the reason naming its filter; a unit's
  changes stay one form, shown as the unit with them in place; a unit
  with no change passes; a change whose original is not in the unit
  cannot be accepted; accepted changes land;
- `--effort` from `[engines] filter_effort` (default low) goes on
  claude-headless filter turns only;
- the filters start a fresh session, once: the session ref is dropped on
  reaching them (and, for an instance already there, on its next filter
  turn), the context carries the brief, the chosen filters, the
  principles, the style laws and the essay, and none of construction's
  turns.

Hermetic: the fixture world of test_workflow_page and the fake Doc road
of test_workflow_landing; no network.
Run: python3 tests/test_workflow_filters_fast.py
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_workflow_landing as tl  # noqa: E402  (the fake Doc road)
from test_workflow_page import FAKE, call, raises, world  # noqa: E402

from authorlm import api  # noqa: E402
from authorlm.engines import base, claude_headless as ch  # noqa: E402
from authorlm.workflow import core  # noqa: E402

PASSED = 0


def check(label: str, cond: bool, detail: object = "") -> None:
    global PASSED
    print(f"  [{'ok' if cond else 'FAIL'}] {label}"
          + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        raise AssertionError(label)
    PASSED += 1


def replace(original: str, text: str) -> dict:
    return {"kind": "replace", "original": original, "where": "", "quote": "",
            "text": text}


def state(ws: str, iid: str) -> dict:
    db = api.open_db(ws)
    return core.get_instance(db, api.get_manuscript(db, "MS"), iid)["engine_state"]


def to_filters(ws: str) -> str:
    """Construction worked (one unit accepted, one discussed), a principle
    recorded, then on to the filters with two chosen."""
    iid = call(ws, "start", essay="one", kind="refine")["id"]
    call(ws, "brief", id=iid, brief="Keep it plain for a listener.")
    call(ws, "skip", id=iid, reason="No letter this time.", to="construction")
    call(ws, "propose", id=iid)
    call(ws, "act", id=iid, label="p1", action="accept")
    call(ws, "discuss", id=iid, label="p1", text="CONSTRUCTION-TALK about p1")
    call(ws, "principle", id=iid, words="no rhetorical questions",
         scope="this essay")
    check("construction's turns hold a session ref",
          (state(ws, iid).get("session_ref") or "").startswith("fake-ref-"))
    call(ws, "skip", id=iid, reason="The rest is fine.", to="wrapup")
    call(ws, "wrapup", id=iid)
    call(ws, "act", id=iid, label="w:removed:1", action="reject")
    call(ws, "act", id=iid, label="w:placeholders:1", action="reject")
    v = call(ws, "skip", id=iid, reason="The wrap-up is done.", to="filters")
    check("at the filters", v["instance"]["step"] == "filters")
    call(ws, "filters", id=iid, names=["copyedit", "concision"])
    return iid


def test_fresh_session_at_the_filters() -> None:
    tl.reset_road()
    with world() as (ws, _root):
        iid = to_filters(ws)
        st = state(ws, iid)
        check("reaching the filters drops the session ref, marked once",
              "session_ref" not in st
              and st.get(core.FRESH_SESSION_KEY) == core.FRESH_SESSION_AT, st)
        # p1 passes and the walk goes on to p2 in the same call, which
        # stops it with a change for the author.
        FAKE.queue.append({"changes": [], "reason": ""})
        FAKE.queue.append({"proposed": None, "reason": "copyedit: a fix",
                           "changes": [replace("Not in this unit", "x")]})
        n = len(FAKE.contexts)
        call(ws, "propose", id=iid)
        ctx = FAKE.contexts[n]
        names = {b["name"]: b for b in ctx["standing"]}
        check("the first filter turn has no session to resume",
              not (ctx["instance"]["engine_state"] or {}).get("session_ref"))
        check("it carries none of construction's turns (the model's replies)",
              ctx["turns"] == [] and "on that: The author is" not in json.dumps(ctx),
              ctx["turns"])
        decided = names["author-decisions"]["text"]
        check("but the author's own words from construction, and the wrap-up "
              "items he declined, are in its standing context",
              "[discuss p1] CONSTRUCTION-TALK about p1" in decided
              and "declined" in decided and "A cut story." in decided, decided)
        check("its standing context: the brief, the chosen filters, the "
              "principles, the style laws block, the essay",
              names["author-brief"]["text"] == "Keep it plain for a listener."
              and names["filters"]["names"] == ["concision", "copyedit"]
              and "no rhetorical questions" in names["author-decisions"]["text"]
              and "scope: this essay" in names["author-decisions"]["text"]
              and "style-rules" in names
              and ctx["essay"].startswith("# One\n\nA tightened paragraph."),
              names["author-decisions"])
        check("the letter-in-force block is left out at the filters",
              names["letter-in-force"]["text"] == "")
        ref = f"fake-ref-{n + 1}"
        ctx = FAKE.contexts[n + 1]
        check("the next filter turn resumes the filters' own session",
              ctx["instance"]["engine_state"].get("session_ref") == ref
              and [t["step"] for t in ctx["turns"]] == ["filters"],
              ctx["instance"]["engine_state"])


def test_instance_already_at_the_filters_gets_one_fresh_session() -> None:
    tl.reset_road()
    with world() as (ws, _root):
        iid = to_filters(ws)
        db = api.open_db(ws)
        # As the owner's instance stood: at the filters, a ref from the long
        # session, and no mark.
        db.update("workflow_instances", iid,
                  {"engine_state": json.dumps({"session_ref": "old-long-session"})})
        # p1 passes; the walk goes on to p2 in the same call.
        FAKE.queue.append({"changes": [], "reason": ""})
        FAKE.queue.append({"proposed": None, "reason": "copyedit: a fix",
                           "changes": [replace("Not in this unit", "x")]})
        n = len(FAKE.contexts)
        call(ws, "propose", id=iid)
        check("its next filter turn starts a new session",
              not FAKE.contexts[n]["instance"]["engine_state"].get("session_ref"))
        st = state(ws, iid)
        check("and the mark is set, with the new session's ref",
              st.get(core.FRESH_SESSION_KEY) == core.FRESH_SESSION_AT
              and st.get("session_ref") == FAKE.session_ref, st)
        check("once only: the turn after resumes it",
              FAKE.contexts[n + 1]["instance"]["engine_state"].get("session_ref")
              == f"fake-ref-{n + 1}")


def test_changes_only_one_form_and_landing() -> None:
    tl.reset_road()
    with world() as (ws, root):
        iid = to_filters(ws)
        FAKE.queue.append({
            "proposed": None,
            "reason": "concision: \"A tightened\" becomes \"A tight\".\n"
                      "copyedit: \"paragraph.\" becomes \"paragraph!\".",
            "changes": [replace("A tightened", "A tight"),
                        replace("paragraph.", "paragraph!")]})
        v = call(ws, "propose", id=iid)
        msg = FAKE.sent[-1]
        check("the filter turn asks for its changes only, each line naming "
              "its filter",
              "Return only what changes, as `changes`" in msg
              and "never write the unit back whole" in msg
              and "opening with the name of the filter that made it" in msg, msg)
        u = {x["label"]: x for x in v["walk"]["units"]}
        p1 = u["p1"]
        check("two changes at one unit stay one form, not split",
              p1["state"] == "pending" and p1.get("merged")
              and not p1.get("children") and "p1:c1" not in u, p1)
        check("the form shows the unit with both changes in place",
              p1["form"]["proposed"] == "A tight paragraph!", p1["form"])
        check("each change's reason names its filter",
              p1["form"]["reason"].splitlines()[0].startswith("concision:")
              and p1["form"]["reason"].splitlines()[1].startswith("copyedit:"))
        v = call(ws, "act", id=iid, label="p1", action="accept")
        p1 = next(x for x in v["walk"]["units"] if x["label"] == "p1")
        check("accepted, the unit's text has both changes",
              p1["state"] == "accepted" and p1["text"] == "A tight paragraph!", p1)
        FAKE.queue.append({"proposed": None, "reason": "", "changes": []})
        FAKE.queue.append({"proposed": None, "reason": "copyedit: a fix",
                           "changes": [replace("Not in this unit", "x")]})
        v = call(ws, "propose", id=iid)
        p2 = next(x for x in v["walk"]["units"] if x["label"] == "p2")
        check("a unit with no change passes, and the walk goes on to the "
              "next in the same call", p2["state"] == "passed", p2)
        p3 = next(x for x in v["walk"]["units"] if x["label"] == "p3")
        check("a change whose original is not in the unit is flagged",
              p3["state"] == "pending" and p3["form"].get("unapplied"), p3["form"])
        raises(lambda: call(ws, "act", id=iid, label="p3", action="accept"),
               "cannot be applied")
        call(ws, "act", id=iid, label="p3", action="redo", blurbs=["wrong quote"])
        check("a redo at the filters asks for changes only too",
              "Return only what changes" in FAKE.sent[-1], FAKE.sent[-1])
        call(ws, "act", id=iid, label="p3", action="accept")
        v = call(ws, "advance", id=iid)
        text = (root / "one.md").read_text()
        check("leaving the filters lands the accepted changes",
              v["instance"]["step"] == "lint" and "A tight paragraph!" in text, text)


def test_filter_effort() -> None:
    check("default effort is low", ch.filter_effort({}) == "low")
    check("the setting is read",
          ch.filter_effort({"engines": {"filter_effort": "Medium"}}) == "medium")
    check("\"default\" sends no flag",
          ch.filter_effort({"engines": {"filter_effort": "default"}}) is None)
    try:
        ch.filter_effort({"engines": {"filter_effort": "tiny"}})
        raise AssertionError("an unknown effort must be an error")
    except base.NotConfigured as err:
        check("an unknown value is an error naming the setting",
              "filter_effort" in str(err))
    eng = ch.ClaudeHeadlessEngine("opus", binary="/bin/claude", effort="low")

    def turn(step: str) -> base.Turn:
        return base.Turn.of({"instance": {"id": "wi-x", "file": "one.md",
                                          "engine_state": {}, "step": step},
                             "standing": [], "essay": "", "turns": []})
    check("a filter turn gets --effort; others do not",
          eng.effort_for(turn("filters")) == "low"
          and eng.effort_for(turn("lint")) == "low"
          and eng.effort_for(turn("construction")) is None
          and eng.effort_for(turn("letter")) is None)
    argv = eng.command(workspace="/w", manuscript="MS", session_id="s",
                       resume=True, effort="low")
    plain = eng.command(workspace="/w", manuscript="MS", session_id="s",
                        resume=True)
    i = argv.index("--effort")
    check("the command carries --effort low only when asked",
          argv[i + 1] == "low" and "--effort" not in plain
          and len(argv) == len(plain) + 2)


def test_edit_with_a_note_keeps_the_authors_text() -> None:
    """An edit sent back to the engine for its [note] is answered with
    changes to the author's text; the form is the author's text with them
    in place, never the original with changes that do not fit. And
    "Keep my text" (`as_is`) records an edit with a bracket, unsent."""
    tl.reset_road()
    with world() as (ws, root):
        iid = to_filters(ws)
        FAKE.queue.append({"proposed": None, "reason": "copyedit: a fix",
                           "changes": [replace("A tightened", "A tight")]})
        call(ws, "propose", id=iid)
        mine = "My own words here, quite different. [Query: is this clear?]"
        FAKE.queue.append({"proposed": None,
                           "reason": "plain-reader: the query is answered",
                           "changes": [{"kind": "cut", "original": " [Query: is this clear?]",
                                        "where": "", "quote": "", "text": ""},
                                       replace("quite different", "very different")]})
        v = call(ws, "act", id=iid, label="p1", action="edit", text=mine)
        p1 = next(x for x in v["walk"]["units"] if x["label"] == "p1")
        check("the form is the author's text with the engine's changes on it",
              p1["state"] == "pending"
              and p1["form"]["proposed"] == "My own words here, very different."
              and not p1["form"].get("unapplied"), p1["form"])
        v = call(ws, "act", id=iid, label="p1", action="accept")
        p1 = next(x for x in v["walk"]["units"] if x["label"] == "p1")
        check("accepted, it is that text",
              p1["text"] == "My own words here, very different.", p1)
        FAKE.queue.append({"proposed": None, "reason": "", "changes": [replace("second", "2nd")]})
        call(ws, "propose", id=iid)
        sent = len(FAKE.sent)
        keep = "The second one, kept. [Suggestion: Query: left on purpose]"
        v = call(ws, "act", id=iid, label="p2", action="edit", text=keep, as_is=True)
        p2 = next(x for x in v["walk"]["units"] if x["label"] == "p2")
        check("Keep my text records a bracketed edit as written, no model turn",
              p2["state"] == "edited" and p2["text"] == keep and len(FAKE.sent) == sent, p2)


def test_an_edit_replaces_the_whole_section_when_it_lands() -> None:
    """A filter form with one change, then the author's edit of the whole
    section: landing puts the author's section in place of the section,
    never in place of the one span the change touched (seen 2026-11-28:
    the heading and notes doubled, an old sentence left behind)."""
    tl.reset_road()
    with world() as (ws, root):
        iid = call(ws, "start", essay="two", kind="refine")["id"]
        call(ws, "skip", id=iid, reason="No letter this time.", to="filters")
        call(ws, "filters", id=iid, names=["copyedit"])
        FAKE.queue.append({"proposed": None, "reason": "copyedit: a fix",
                           "changes": [replace("In A.", "In A!")]})
        v = call(ws, "propose", id=iid)
        first = next(u for u in v["walk"]["units"] if u["state"] == "pending")
        mine = first["before"].replace("In A.", "My own A, rewritten.")
        call(ws, "act", id=iid, label=first["label"], action="edit", text=mine)
        while not call(ws, "instance", id=iid)["walk"]["end"]:
            FAKE.queue.append({"proposed": None, "reason": "", "changes": []})
            call(ws, "propose", id=iid)
        call(ws, "advance", id=iid)
        text = (root / "two.md").read_text()
        check("the edited section stands once, in place of the old",
              text.count("## A") == 1 and "My own A, rewritten." in text
              and "In A." not in text and text.count("## B") == 1
              and "In B." in text, text)


def test_a_cut_or_move_at_the_filters_keeps_its_kind() -> None:
    """Cut and Move on a filter unit must not be forced into a whole-unit
    replace of the display text: that left a move where it stood (the
    display text is the unit unchanged) and turned a cut into an empty
    replace that left blank lines (seen after #569)."""
    tl.reset_road()
    with world() as (ws, root):
        iid = call(ws, "start", essay="two", kind="refine")["id"]
        call(ws, "skip", id=iid, reason="No letter this time.", to="filters")
        call(ws, "filters", id=iid, names=["copyedit"])
        FAKE.queue.append({"proposed": None, "reason": "", "changes": []})
        v = call(ws, "propose", id=iid)
        tops = [u for u in v["walk"]["units"]
                if u.get("before") and not u.get("parent")]
        first, second = tops[0], tops[1]
        anchor = next(p for p in second["before"].split("\n\n") if p.strip())
        call(ws, "act", id=iid, label=first["label"], action="move",
             where="after", quote=anchor[:40])
        v = call(ws, "instance", id=iid)
        moved = next(u for u in v["walk"]["units"] if u["label"] == first["label"])
        text = v["walk"]["text"]
        check("a move at the filters stays a move in the working text",
              moved["state"] == "edited"
              and (moved.get("applied") or [{}])[0].get("kind") == "move"
              and text.index(anchor) < text.index(
                  next(p for p in first["before"].split("\n\n") if p.strip())),
              {"applied": moved.get("applied"), "text": text[:400]})
    tl.reset_road()
    with world() as (ws, root):
        iid = call(ws, "start", essay="two", kind="refine")["id"]
        call(ws, "skip", id=iid, reason="No letter.", to="filters")
        call(ws, "filters", id=iid, names=["copyedit"])
        FAKE.queue.append({"proposed": None, "reason": "", "changes": []})
        v = call(ws, "propose", id=iid)
        first = next(u for u in v["walk"]["units"]
                     if u.get("before") and not u.get("parent")
                     and u["state"] in ("pending", "open", "passed"))
        gone = next(p for p in first["before"].split("\n\n") if p.strip())
        call(ws, "act", id=iid, label=first["label"], action="cut")
        v = call(ws, "instance", id=iid)
        cut = next(u for u in v["walk"]["units"] if u["label"] == first["label"])
        check("a cut at the filters stays a cut and leaves no empty slot",
              cut["state"] == "edited"
              and (cut.get("applied") or [{}])[0].get("kind") == "cut"
              and gone not in v["walk"]["text"]
              and "\n\n\n\n" not in v["walk"]["text"],
              {"applied": cut.get("applied"), "text": v["walk"]["text"][:400]})


def test_landing_guard_against_doubled_headings_and_notes() -> None:
    from authorlm.workflow.landing import _doubled
    check("a landing that would double a heading or a note is caught",
          _doubled("## A\n\nx\n\n[^1]: n", "## A\n\nx\n\n## A\n\ny\n\n[^1]: n\n\n[^1]: n")
          == ["the heading '## A'", "the note '1'"])
    check("one the file already held twice is not blamed on the landing",
          _doubled("## A\n\n## A", "## A\n\n## A") == [])


def test_the_manuscripts_own_filters_are_on_the_filter_step() -> None:
    """The owner, 2026-12-11, missing the storytelling filter on the
    workflow's list: "We know what the manuscript is, so we should be able
    to get that list and put it in there." """
    from authorlm import filters
    tl.reset_road()
    with world() as (ws, _root):
        db = api.open_db(ws)
        filters.add_filter(api.get_manuscript(db, "MS"), "storytelling",
                           '---\nclass = "global"\nstate = "not used"\n---\n\n'
                           "# Storytelling: scenes for a listener\n\n"
                           "STORY-RULES: one actor's turn to a paragraph.\n")
        iid = to_filters(ws)
        v = call(ws, "instance", id=iid)
        names = [p["name"] for p in v["checklist"]["passes"]]
        own = next((p for p in v["checklist"]["passes"]
                    if p["name"] == "storytelling"), None)
        check("the manuscript's own filter is on the list, unticked, "
              "with its summary, before the line passes",
              own is not None and own["stage"] == "manuscript"
              and own["summary"].startswith("Storytelling")
              and names.index("storytelling") == (
                  names.index("plain-reader") - 1 if "plain-reader" in names
                  else len(names) - 1), names)
        v = call(ws, "filters", id=iid, names=["copyedit", "storytelling"])
        want = sorted(["copyedit", "storytelling"], key=names.index)
        check("it can be chosen, and runs in its place",
              v["instance"]["filters"] == want,
              v["instance"]["filters"])
        raises(lambda: call(ws, "filters", id=iid, names=["no-such"]),
               "not in the standard order")
        FAKE.queue.append({"changes": [], "reason": ""})
        FAKE.queue.append({"changes": [], "reason": ""})
        FAKE.queue.append({"changes": [], "reason": ""})
        n = len(FAKE.contexts)
        call(ws, "propose", id=iid)
        block = {b["name"]: b for b in FAKE.contexts[n]["standing"]}["filters"]
        check("the engine is given the filter's own text, not a missing one",
              "STORY-RULES" in block["text"] and "storytelling" not in block["missing_filters"]
              and "## storytelling" in block["text"], block)


def test_scene_breaks_are_sections_and_each_change_its_own_card() -> None:
    """The owner, 2026-12-11: "Make the scene breaks count as sections."
    A story with no subheadings goes scene by scene at the filters, and a
    scene's changes come one card each, not accepted together."""
    tl.reset_road()
    with world() as (ws, root):
        (root / "preface.md").write_text(
            "# Preface\n\nTara set out. She walked far.\n\nShe was tired.\n\n"
            "---\n\nThe city shone.\n\n* * *\n\nShe came home.\n")
        iid = call(ws, "start", essay="preface", kind="refine")["id"]
        call(ws, "skip", id=iid, reason="Straight to the filters.", to="filters")
        call(ws, "filters", id=iid, names=["copyedit"])
        FAKE.queue.append({"proposed": None, "reason": "copyedit: two fixes",
                           "changes": [replace("She walked far.", "She walked a long way."),
                                       replace("She was tired.", "She was weary.")]})
        v = call(ws, "propose", id=iid)
        units = v["walk"]["units"]
        heads = [u["label"] for u in units if u["kind"] == "section"]
        check("three scenes, the break lines in none",
              heads == ["s1", "s2", "s3"]
              and units[0]["before"] == "Tara set out. She walked far.\n\nShe was tired."
              and not any("---" in u["before"] or "* * *" in u["before"] for u in units),
              [(u["label"], u["before"]) for u in units])
        check("the scene's two changes are two cards",
              units[0]["state"] == "split"
              and [u["label"] for u in units[1:3]] == ["s1:c1", "s1:c2"]
              and all(u["state"] == "pending" for u in units[1:3]), units[:3])
        call(ws, "act", id=iid, label="s1:c1", action="accept")
        v = call(ws, "act", id=iid, label="s1:c2", action="reject")
        text = v["walk"]["text"]
        check("each is ruled on its own",
              "She walked a long way." in text and "She was tired." in text
              and "---" in text and "* * *" in text, text)
        from authorlm.workflow import landing
        db = api.open_db(ws)
        ms = api.get_manuscript(db, "MS")
        landed, units = landing.plan(db, ms, core.get_instance(db, ms, iid))
        check("the accepted card lands; the rejected one changes nothing",
              [(u["label"], u["status"]) for u in units if u["step"] == "filters"]
              == [("s1:c1", "land")]
              and "She walked a long way." in landed and "She was tired." in landed,
              [(u["label"], u["status"]) for u in units])


def main() -> None:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        print(t.__name__)
        t()
    print(f"{PASSED} checks passed")


if __name__ == "__main__":
    main()
