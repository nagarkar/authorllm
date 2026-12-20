"""The Workflows page (`workflow_page.dispatch`, `/api/workflow`): an essay's
workflow driven from the app on a fake engine, step by step.

Source: docs/plans/filter-lens-consolidation.md §11.9 and §12 row 5. These
checks pin: the list of workflows per essay with the current step; the
start step's recommendations accepted or declined one by one (Q1, Q3); the
letter's findings with tiers, ruled with a reason, its passes needed or
not and its paragraph notes (Q4, Q21d, Q21e); the unit form's four actions
(accept, reject keeping the original, redo with blurbs, edit with or
without a bracket; Q8a, Q8b, Q11), reopen, the engine's suggested blurbs
on the list at once; the beat plan step (Q18); the wrap-up and its
principles (Q23, Q24); the filter checklist pre-ticked from the last
instance and the letter, in the standard order (Q12); skips with one
sentence; engine and unit switches with a reason (Q6-Q8); usage totals
(Q7); and that the page never writes the essay file.

Hermetic: a temp workspace, a temp library, a fake engine; no network.
Run: python3 tests/test_workflow_page.py
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import threading
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

os.environ["AUTHORLM_CONFIG"] = "/nonexistent/authorlm-test/config.toml"
os.environ["AUTHORLM_ENV"] = "/nonexistent/authorlm-test/.env"
os.environ["AUTHORLM_CLIENT"] = "none"

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from authorlm import audiobook_server, filters, workflow_page  # noqa: E402
from authorlm.cli import main as cli_main  # noqa: E402
from authorlm.workflow import context, contract  # noqa: E402

PASSED = 0

TOC = '''[[chapter]]
file = "preface.md"

[[chapter]]
file = "one.md"

[[chapter]]
file = "two.md"
register = "protected"
'''

ONE = ("# One\n\nThe first paragraph.\n\nThe second paragraph.\n\n"
       "The third paragraph.\n")
FILES = {"preface.md": "# Preface\n\nWhy this book.\n", "one.md": ONE,
         "two.md": "# Two\n\n## A\n\nIn A.\n\n## B\n\nIn B.\n"}

ORDER = '''
order = ["cross-references", "concision", "audio-friendly", "copyedit"]

[pass.cross-references]
default = "ticked"

[pass.audio-friendly]
default = "audiobook"
'''

LETTER = """The essay holds; two problems.

*Findings*

1. The claim drifts
- **Where:** the second paragraph, "second"
- **What is wrong:** it claims more than it shows.
- **Why it matters:** the reader stops trusting it.
- **Direction:** narrow the claim.
- **Tier:** must

2. The ending repeats the opening
- **Tier:** could

*Keep*
- the first paragraph's plainness

*Passes*
- cross-references: not needed — no pointers to other essays
- concision: needed — the middle is wordy
- audio-friendly: not needed — short sentences already
- copyedit: needed — always

*Paragraph notes*
- "The third": too abstract; give an example.

*Blurbs*
- claims too much
"""


def check(label: str, cond: bool, detail: object = "") -> None:
    global PASSED
    print(f"  [{'ok' if cond else 'FAIL'}] {label}"
          + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        raise AssertionError(label)
    PASSED += 1


def raises(fn, needle: str = "") -> str:
    try:
        fn()
    except (ValueError, LookupError) as err:
        if needle and needle not in str(err):
            raise AssertionError(f"expected '{needle}' in: {err}")
        return str(err)
    raise AssertionError("expected an error")


class FakeEngine:
    """Answers from a script keyed on the message; remembers each one."""

    def __init__(self):
        self.sent: list[str] = []
        self.contexts: list[dict] = []
        self.books: list[tuple] = []
        self.name, self.model = "claude-headless", ""
        self.session_ref: str | None = None
        self.letter = LETTER
        self.queue: list[dict] = []

    gate: threading.Event | None = None
    fail: str | None = None

    def send(self, instance_context: dict, message: str) -> dict:
        from authorlm.engines import base
        base.report_progress(requests=1, last="essay_summaries")
        if self.gate is not None:
            self.gate.wait(10)
        if self.fail:
            raise base.EngineError(self.fail)
        self.sent.append(message)
        self.contexts.append(instance_context)
        # What a real engine does to find its book (engines.base.manuscript_of).
        self.books.append(base.manuscript_of(base.Turn.of(instance_context)))
        self.session_ref = f"fake-ref-{len(self.sent)}"
        usage = {"input": 100, "cached": 50, "output": 20, "dollars": 0.0,
                 "est_subscription": 0.01}
        base = {"usage": usage, "requests": [], "suggested_blurbs": []}
        if self.queue:
            # A scripted reply for the next turn (tests of change kinds).
            return {**base, "text": "", "reason": "scripted", "proposed": "",
                    **self.queue.pop(0)}
        if message.startswith("Recommend"):
            return {**base, "text": json.dumps({"recommendations": [
                {"list": "voice", "essay": "preface.md", "change": "add",
                 "reason": "the book's voice is set there"},
                {"list": "reference", "essay": "two.md", "change": "add",
                 "reason": "two defines the term"}]}),
                    "reason": "", "proposed": ""}
        if message.startswith("Write the editorial letter"):
            return {**base, "text": self.letter, "reason": "", "proposed": "",
                    "suggested_blurbs": ["too abstract"]}
        if message.startswith("The walk has reached the end"):
            return {**base, "reason": "", "proposed": "", "text": json.dumps({
                "removed": [{"text": "A cut story.", "proposal": "",
                             "reason": "drop: it repeats two.md"}],
                "placeholders": [{"text": "[TK date]", "proposal": "In 1990",
                                  "reason": "the date the author gave"}],
                "terms": [],
                "principles": [{"words": "no rhetorical questions",
                                "scope": "this essay"}]})}
        if message.startswith("Beat"):
            if "paragraph 3 " in message.split("\n")[0]:
                # Nothing more to write: the beat is complete.
                return {**base, "text": "the section is complete", "reason": "",
                        "proposed": ""}
            if "propose its plan" in message.split("\n")[0]:
                return {**base, "text": "", "reason": "it opens the case",
                        "proposed": "Section 1 states the problem."}
            return {**base, "text": "", "reason": "the first move",
                    "proposed": "A drafted paragraph."}
        if message.startswith("Redo"):
            return {**base, "text": "", "reason": "shorter now",
                    "proposed": "A shorter second.",
                    "suggested_blurbs": ["still wordy"]}
        if message.startswith("The author edited"):
            return {**base, "text": "", "reason": "worked in the note",
                    "proposed": "The second, with an example."}
        if message.startswith("Reopen"):
            return {**base, "text": "", "reason": "again", "proposed": "First, again."}
        if message.startswith("Unit p3") or message.startswith("Unit s2"):
            # A unit with nothing to change passes without stopping.
            return {**base, "text": "nothing to change", "reason": "",
                    "proposed": ""}
        if message.startswith("Unit"):
            return {**base, "text": "", "reason": "tightened it (Finding F1)",
                    "proposed": "A tightened paragraph."}
        return {**base, "text": f"on that: {message[:20]}", "reason": "",
                "proposed": ""}


FAKE = FakeEngine()
# The engines package registers the real engines when it is first imported;
# import it first so the fake registered after it is the one the page gets.
import authorlm.engines  # noqa: E402,F401
contract.register_engine("claude-headless", lambda model: FAKE)
contract.register_engine("openai-api", lambda model: FAKE)


@contextlib.contextmanager
def world():
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        ws = tmp / "ws"
        root = ws / "MS"
        root.mkdir(parents=True)
        (root / "toc.toml").write_text(TOC)
        for name, text in FILES.items():
            (root / name).write_text(text)
        lib = tmp / "lib"
        lib.mkdir()
        (lib / "charter.md").write_text("You are the author's partner.")
        (lib / "order.toml").write_text(ORDER)
        # The shared filter library is the manuscript's too, so the filter
        # step would list it (context.manuscript_filters): an empty one
        # here, and a test adds a manuscript filter where it needs one.
        (tmp / "filter-lib").mkdir()
        saved = {k: os.environ.get(k) for k in (context.LIBRARY_ENV, filters.LIBRARY_ENV)}
        os.environ[context.LIBRARY_ENV] = str(lib)
        os.environ[filters.LIBRARY_ENV] = str(tmp / "filter-lib")
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                cli_main(["--workspace", str(ws), "init", "--name", "MS",
                          "--path", str(root), "--extraction", "off"])
            yield str(ws), root
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


def call(ws: str, method: str, **params):
    return workflow_page.dispatch(method, {"manuscript": "MS", **params},
                                  workspace=ws)


def turn_started(ws: str, iid: str, timeout: float = 10) -> dict:
    """The instance view once its running job's engine has been sent the
    turn (the fake reports progress inside `send`, after the context is
    built). The job's thread starts on its own schedule; a check made the
    moment the request returns can run before it (seen 2026-11-26: the
    job's progress still empty)."""
    import time
    end = time.monotonic() + timeout
    while True:
        v = call(ws, "instance", id=iid)
        if (v["job"] or {}).get("progress", {}).get("requests") or time.monotonic() > end:
            return v
        time.sleep(0.02)


def test_overview_and_start_recommendations() -> None:
    with world() as (ws, _root):
        ov = call(ws, "overview")
        check("every essay of the reading order is listed",
              [e["file"] for e in ov["essays"]] == ["preface.md", "one.md", "two.md"])
        check("planned engines are not offered",
              ov["engines"] == ["claude-headless", "openai-api"], ov["engines"])
        started = call(ws, "start", essay="one", kind="refine", brief="tighten it")
        iid = started["id"]
        ov = call(ws, "overview")
        one = next(e for e in ov["essays"] if e["file"] == "one.md")
        check("the essay shows its instance and current step",
              one["open"] == iid and one["instances"][0]["step"] == "start")
        v = call(ws, "recommend", id=iid)
        recs = v["recommendations"]["items"]
        check("recommendations come back with a reason each",
              len(recs) == 2 and all(r["reason"] for r in recs), recs)
        v = call(ws, "rec", id=iid, list="voice", essay="preface.md",
                 change="add", verdict="accept", reason=recs[0]["reason"])
        check("accepting a recommendation adds the essay to its list",
              v["instance"]["voice"] == ["preface.md"])
        v = call(ws, "rec", id=iid, list="reference", essay="two.md",
                 change="add", verdict="decline")
        answers = {r["essay"]: r["answer"] for r in v["recommendations"]["items"]}
        check("each recommendation shows the author's answer",
              answers == {"preface.md": "accepted", "two.md": "declined"}, answers)
        check("a declined one changes nothing", v["instance"]["reference"] == [])
        v = call(ws, "list", id=iid, list="aware", essay="two", change="add",
                 words="keep it in mind")
        check("the author adds an essay to a list directly",
              v["instance"]["aware"] == ["two.md"])
        check("the protected register is read from the toc flag only",
              call(ws, "instance", id=iid)["protected"] is False)


def _to_letter(ws: str) -> str:
    iid = call(ws, "start", essay="one", kind="refine")["id"]
    call(ws, "advance", id=iid)
    return iid


def test_sources_reach_the_engine_whole() -> None:
    """A draft named on the Sources list is sent whole to every turn,
    labelled as outside the book; a file outside `_drafts/` is not taken.
    No read request serves drafts, so this list is the only way in."""
    with world() as (ws, root):
        drafts = root / "_drafts"
        drafts.mkdir()
        (drafts / "outline.md").write_text("# Outline\n\nThe four questions.\n")
        iid = call(ws, "start", essay="one", kind="refine")["id"]
        v = call(ws, "instance", id=iid)
        check("the page offers the drafts for the Sources list",
              v["drafts"] == ["_drafts/outline.md"], v["drafts"])
        for bad in ("two.md", "_drafts/nothing.md", "../outline.md"):
            err = raises(lambda: call(ws, "list", id=iid, list="sources",
                                      essay=bad, change="add"))
            check(f"{bad} is not taken as a source", "_drafts/" in err, err)
        call(ws, "list", id=iid, list="sources", essay="_drafts/outline.md",
             change="add")
        call(ws, "recommend", id=iid)
        block = next(b for b in FAKE.contexts[-1]["standing"]
                     if b["name"] == "sources")
        check("the draft goes to the engine whole, marked outside the book",
              "The four questions." in block["text"]
              and "[source, not part of the book]" in block["text"]
              and block["files"] == ["_drafts/outline.md"], block)
        essays = next(b for b in FAKE.contexts[-1]["standing"]
                      if b["name"] == "essays")
        check("and is not sent as an essay of the book",
              "outline" not in essays["text"])
        call(ws, "list", id=iid, list="sources", essay="_drafts/outline.md",
             change="remove")
        call(ws, "recommend", id=iid)
        block = next(b for b in FAKE.contexts[-1]["standing"]
                     if b["name"] == "sources")
        check("removed from the list, it is no longer sent", block["text"] == "")


def test_letter() -> None:
    with world() as (ws, _root):
        iid = _to_letter(ws)
        raises(lambda: call(ws, "advance", id=iid), "waits for the letter")
        v = call(ws, "letter", id=iid)
        L = v["letter"]
        check("the letter's findings are on the record with tiers",
              [(f["item"], f["tier"]) for f in L["findings"]]
              == [("F1", "must"), ("F2", "could")], L["findings"])
        check("a finding keeps where, what, why and direction",
              L["findings"][0]["direction"] == "narrow the claim.")
        check("passes needed and not needed, with the clause of reason",
              L["passes"]["cross-references"] == {"needed": False,
                                                  "reason": "no pointers to other essays"}
              and L["passes"]["concision"]["needed"], L["passes"])
        mixed = workflow_page.parse_letter(
            "*Passes*\n- concision: needed — repetition in the middle\n",
            ["repetition", "concision"])["passes"]
        check("a pass named inside another pass's reason is not marked",
              list(mixed) == ["concision"], mixed)
        check("paragraph notes listed, not ruled one by one",
              L["notes"] == ['"The third": too abstract; give an example.'])
        check("keep list", L["keep"] == ["the first paragraph's plainness"])
        check("the letter's blurbs reach the manuscript's list",
              "claims too much" in [b["text"] for b in v["blurbs"]])
        v = call(ws, "letter", id=iid)
        check("a letter none of whose findings is ruled may be redrafted; "
              "the redraft replaces its findings",
              [f["item"] for f in v["letter"]["findings"]] == ["F1", "F2"],
              v["letter"]["findings"])
        v = call(ws, "letter_reply", id=iid, text="F2 is not a problem here")
        check("a reply on the letter is discussion on the record",
              v["letter"]["discussion"][-1]["author"] == "F2 is not a problem here")
        call(ws, "finding", id=iid, item="F1", verdict="accept", reason="yes")
        raises(lambda: call(ws, "letter", id=iid), "being ruled")
        v = call(ws, "finding", id=iid, item="F2", verdict="reject",
                 reason="the echo is deliberate")
        check("each finding carries its verdict and reason",
              [(f["verdict"], f["reason"]) for f in v["letter"]["findings"]]
              == [("accept", "yes"), ("reject", "the echo is deliberate")])
        raises(lambda: call(ws, "accept_letter", id=iid), "rule each")
        v = call(ws, "advance", id=iid)
        check("construction once every finding is ruled",
              v["instance"]["step"] == "construction")


def _to_construction(ws: str) -> str:
    iid = _to_letter(ws)
    call(ws, "letter", id=iid)
    call(ws, "finding", id=iid, item="F1", verdict="accept")
    call(ws, "finding", id=iid, item="F2", verdict="defer")
    call(ws, "advance", id=iid)
    return iid


def test_unit_form_actions() -> None:
    with world() as (ws, root):
        iid = _to_construction(ws)
        v = call(ws, "instance", id=iid)
        w = v["walk"]
        check("refine walks the findings paragraph by paragraph",
              w["unit"] == "paragraph" and [u["label"] for u in w["units"]]
              == ["p1", "p2", "p3"] and w["next"] == "p1", w)
        v = call(ws, "propose", id=iid)
        u1 = v["walk"]["units"][0]
        check("the form: before, the reason, after",
              u1["state"] == "pending" and u1["before"] == "The first paragraph."
              and u1["form"]["reason"].startswith("tightened")
              and u1["form"]["proposed"] == "A tightened paragraph.", u1)
        work, _sep, state = FAKE.sent[-1].partition("[The letter in force as the author has ruled it")
        check("the unit's message carries the accepted findings only",
              "F1" in work and "F2" not in work)
        check("and, after it, every finding as the author ruled it (verdict, tier)",
              "- F1 [must] accepted: The claim drifts" in state
              and "- F2 [could] deferred: The ending repeats the opening" in state, state)
        check("the unit's message says the letter's Keep list and paragraph "
              "notes itself, not only through the session",
              "Keep (from the letter):\n- the first paragraph's plainness" in FAKE.sent[-1]
              and 'Paragraph notes (from the letter' in FAKE.sent[-1]
              and '- "The third": too abstract; give an example.' in FAKE.sent[-1],
              FAKE.sent[-1])
        v = call(ws, "act", id=iid, label="p1", action="accept")
        check("accept: the proposal becomes the unit's text",
              v["walk"]["units"][0]["state"] == "accepted"
              and v["walk"]["units"][0]["text"] == "A tightened paragraph.")
        check("the walk moves on", v["walk"]["next"] == "p2")
        call(ws, "propose", id=iid)
        raises(lambda: call(ws, "act", id=iid, label="p2", action="redo"),
               "blurb")
        v = call(ws, "act", id=iid, label="p2", action="redo",
                 blurbs=["too wordy"], free="say it in half")
        u2 = v["walk"]["units"][1]
        check("redo: the engine tries again with the blurbs and the words",
              u2["state"] == "pending" and u2["form"]["proposed"] == "A shorter second."
              and "too wordy" in FAKE.sent[-1] and "say it in half" in FAKE.sent[-1])
        texts = [b["text"] for b in v["blurbs"]]
        check("the engine's suggested blurb is on the list at once",
              "still wordy" in texts, texts)
        check("the ticked blurb moves to the top (most recent first)",
              texts[0] == "too wordy", texts)
        v = call(ws, "act", id=iid, label="p2", action="edit",
                 text="The second, [give an example] here.")
        u2 = v["walk"]["units"][1]
        check("an edit with a bracket is a redo at that spot",
              u2["state"] == "pending"
              and u2["form"]["proposed"] == "The second, with an example."
              and "[give an example]" in FAKE.sent[-1])
        v = call(ws, "act", id=iid, label="p2", action="edit",
                 text="My own second paragraph.")
        u2 = v["walk"]["units"][1]
        check("an edit with no bracket is the author's text, no model call",
              u2["state"] == "edited" and u2["text"] == "My own second paragraph.")
        n = len(FAKE.sent)
        v = call(ws, "propose", id=iid)
        u3 = v["walk"]["units"][2]
        check("a unit with no change passes without stopping",
              u3["state"] == "passed" and v["walk"]["next"] is None, u3)
        v = call(ws, "reopen", id=iid, label="p1")
        u1 = v["walk"]["units"][0]
        check("reopen: an accepted unit gets a new form; later units kept",
              u1["state"] == "pending" and u1["form"]["proposed"] == "First, again."
              and v["walk"]["units"][1]["state"] == "edited"
              and len(FAKE.sent) == n + 2)
        v = call(ws, "act", id=iid, label="p1", action="reject")
        check("reject keeps the original",
              v["walk"]["units"][0]["state"] == "rejected"
              and v["walk"]["units"][0]["text"] == "The first paragraph.")
        check("the page never writes the essay file",
              (root / "one.md").read_text() == ONE)
        u = v["usage"]
        check("usage totals per instance, essay and month",
              u["instance"]["turns"] == u["essay"]["turns"] == u["month"]["turns"]
              and u["instance"]["input"] == 100 * u["instance"]["turns"], u)


def test_switches_and_skip() -> None:
    with world() as (ws, _root):
        iid = _to_construction(ws)
        raises(lambda: call(ws, "engine", id=iid, engine="openai-api",
                            model="gpt-x"), "reason")
        v = call(ws, "engine", id=iid, engine="openai-api", model="gpt-x",
                 reason="a different flavour")
        check("an engine switch with a reason is recorded",
              v["instance"]["engine"] == "openai-api"
              and v["decisions"][-1]["kind"] == "engine-switch")
        v = call(ws, "unit", id=iid, unit="section", reason="whole sections now")
        check("a unit switch with a reason is recorded",
              v["instance"]["unit"] == "section"
              and v["decisions"][-1]["kind"] == "unit-switch")
        check("an essay without subheadings goes by paragraph",
              v["walk"]["unit"] == "paragraph" and v["walk"]["fallback"])
        raises(lambda: call(ws, "skip", id=iid, reason="One. Two."), "one sentence")
        v = call(ws, "skip", id=iid, reason="The essay is already rebuilt.")
        check("a skip moves on with its one sentence recorded",
              v["instance"]["step"] == "wrapup"
              and v["skipped"][-1]["reason"] == "The essay is already rebuilt.")


def test_wrapup_and_filters() -> None:
    with world() as (ws, _root):
        iid = _to_construction(ws)
        call(ws, "propose", id=iid)
        call(ws, "act", id=iid, label="p1", action="accept")
        raises(lambda: call(ws, "advance", id=iid), "not reached the end")
        check("the gate says the walk has not reached the end",
              "not reached the end" in call(ws, "instance", id=iid)["gate"])
        call(ws, "propose", id=iid)
        raises(lambda: call(ws, "advance", id=iid), "form waiting")
        call(ws, "act", id=iid, label="p2", action="edit", text="My second.")
        call(ws, "propose", id=iid)  # p3 passes
        v = call(ws, "advance", id=iid)
        check("the wrap-up follows construction", v["instance"]["step"] == "wrapup")
        raises(lambda: call(ws, "advance", id=iid), "not drafted")
        v = call(ws, "wrapup", id=iid)
        check("the wrap-up is sent the essay as construction left it",
              FAKE.contexts[-1]["essay"].startswith("# One\n\nA tightened paragraph."
                                                    "\n\nMy second.\n\nThe third"),
              FAKE.contexts[-1]["essay"])
        raises(lambda: call(ws, "advance", id=iid), "not yet ruled")
        items = v["wrapup"]["items"]
        check("removed passages and placeholders are form items",
              [i["label"] for i in items] == ["w:removed:1", "w:placeholders:1"]
              and items[1]["form"]["proposed"] == "In 1990", items)
        v = call(ws, "act", id=iid, label="w:placeholders:1", action="accept")
        check("a wrap-up item is accepted like a unit",
              v["wrapup"]["items"][1]["state"] == "accepted")
        check("a removed passage with no placement waits open, its reason on it",
              items[0]["state"] == "open" and items[0]["form"]["reason"], items[0])
        wf = (Path(__file__).resolve().parents[1] / "web/audiobook/src/Workflows.tsx").read_text(encoding="utf-8")
        # The owner, 2026-12-11, on wrap-up cards with only Discuss…: "I
        # don't see ... any input for me."
        check("the page gives an open wrap-up item its reason and one ruling "
              "button, Accept",
              'const wOpen = unit.state === "open" && unit.label.startsWith("w:")' in wf
              and '{wOpen && form?.reason && <div className="wf-reason">' in wf
              and "Accept keeps it out; Discuss… to bring it back." in wf)
        v = call(ws, "act", id=iid, label="w:removed:1", action="reject")
        check("a removed passage with no placement is dropped",
              v["wrapup"]["items"][0]["state"] == "rejected")
        check("principles listed with their scope",
              v["wrapup"]["principles"] == [{"words": "no rhetorical questions",
                                             "scope": "this essay"}])
        v = call(ws, "principle", id=iid, words="no rhetorical questions",
                 scope="this essay")
        check("a ticked principle is a candidate style rule, recorded",
              v["principles"][-1]["words"] == "no rhetorical questions"
              and "candidate" in v["principles"][-1]["reason"])
        v = call(ws, "advance", id=iid)
        c = v["checklist"]
        ticks = {p["name"]: p["ticked"] for p in c["passes"]}
        check("the checklist is the standard order",
              [p["name"] for p in c["passes"]]
              == ["cross-references", "concision", "audio-friendly", "copyedit"])
        check("a pass the letter says is not needed starts unticked, with why",
              ticks["cross-references"] is False and "not needed" in
              c["passes"][0]["why"], c["passes"][0])
        check("audio-friendly unticked with no audiobook",
              ticks["audio-friendly"] is False)
        raises(lambda: call(ws, "propose", id=iid), "choose the filters")
        v = call(ws, "filters", id=iid, names=["copyedit", "concision"])
        check("ticking only includes; the order is the standard one",
              v["instance"]["filters"] == ["concision", "copyedit"])
        v = call(ws, "propose", id=iid)
        check("the filter pass names the chosen filters in order",
              "apply concision, copyedit" in FAKE.sent[-1]
              and v["walk"]["units"][0]["state"] == "pending")
        check("the filters walk the text construction kept, not the file",
              [u["before"] for u in v["walk"]["units"]]
              == ["A tightened paragraph.", "My second.", "The third paragraph."]
              and "A tightened paragraph." in FAKE.sent[-1], v["walk"]["units"])
        check("the placeholder accepted at the wrap-up but not in the essay "
              "is listed as unplaced",
              [u["label"] for u in v["unplaced"]] == ["w:placeholders:1"], v["unplaced"])
        call(ws, "act", id=iid, label="p1", action="accept")
        raises(lambda: call(ws, "advance", id=iid), "not reached the end")
        call(ws, "skip", id=iid, reason="The other units are fine.", to="done")
        nxt = call(ws, "start", essay="one", kind="refine")["id"]
        call(ws, "skip", id=nxt, reason="Straight to the filters this time.",
             to="filters")
        c = call(ws, "instance", id=nxt)["checklist"]
        ticks = {p["name"]: p["ticked"] for p in c["passes"]}
        check("a new instance starts from the last instance's ticks",
              ticks == {"cross-references": False, "concision": True,
                        "audio-friendly": False, "copyedit": True}, ticks)


def test_beats() -> None:
    with world() as (ws, _root):
        iid = call(ws, "start", essay="three", kind="new", brief="a new essay")["id"]
        call(ws, "advance", id=iid)
        call(ws, "accept_letter", id=iid)
        v = call(ws, "advance", id=iid)
        w = v["walk"]
        check("a new essay walks beat by beat, the plan first",
              w["mode"] == "beats" and w["next"] == "b1:plan", w)
        v = call(ws, "propose", id=iid)
        u = v["walk"]["units"][0]
        check("the beat's plan is a form with a reason",
              u["label"] == "b1:plan" and u["form"]["proposed"].startswith("Section 1"))
        v = call(ws, "act", id=iid, label="b1:plan", action="accept")
        check("then the beat's text, paragraph by paragraph",
              v["walk"]["next"] == "b1:p1")
        v = call(ws, "propose", id=iid)
        check("the plan goes with the text's request",
              "Section 1 states the problem." in FAKE.sent[-1])
        v = call(ws, "act", id=iid, label="b1:p1", action="reject")
        check("in a new essay, reject drops the paragraph",
              v["walk"]["units"][1]["state"] == "dropped")
        v = call(ws, "beat_done", id=iid)
        check("beat done: the next beat's plan", v["walk"]["next"] == "b2:plan")


def test_beats_carry_keep_and_notes() -> None:
    """The coordinator's addition of 2026-11-26 to the owner's letter-edit
    ask: Keep and the paragraph notes reached a construction turn only
    while the letter was still in the engine's session. Every construction
    message (beat plan and beat text too) now says them, the Keep list in
    the author's version once he edited it."""
    letter = ("No findings.\n\n*Keep*\n- the plain opening\n\n*Paragraph notes*\n"
              "- \"First\": name the stakes.\n")
    with world() as (ws, _root):
        iid = call(ws, "start", essay="three", kind="new", brief="a new essay")["id"]
        call(ws, "advance", id=iid)
        saved, FAKE.letter = FAKE.letter, letter
        try:
            call(ws, "letter", id=iid)
        finally:
            FAKE.letter = saved
        call(ws, "keep", id=iid, items=["the plain opening", "the short close"])
        call(ws, "accept_letter", id=iid)
        call(ws, "advance", id=iid)
        call(ws, "propose", id=iid)
        plan_msg = FAKE.sent[-1]
        check("the beat plan's message carries the author's Keep list and the notes",
              plan_msg.startswith("Beat 1: propose its plan")
              and "Keep (the author's list, in place of the letter's):\n"
                  "- the plain opening\n- the short close" in plan_msg
              and '- "First": name the stakes.' in plan_msg, plan_msg)
        call(ws, "act", id=iid, label="b1:plan", action="accept")
        call(ws, "propose", id=iid)
        check("the beat text's message carries them too",
              "- the short close" in FAKE.sent[-1]
              and '"First": name the stakes.' in FAKE.sent[-1], FAKE.sent[-1])


def test_letter_parsing_edges() -> None:
    marks = workflow_page.parse_letter(
        "*Passes*\n- repetition: needed — the closing recap is not needed\n"
        "- concision: not needed — it is needed only elsewhere\n",
        ["repetition", "concision"])["passes"]
    check("the mark is the word after the pass's name, not one in its reason",
          marks["repetition"]["needed"] is True
          and marks["concision"]["needed"] is False, marks)
    found = workflow_page.parse_letter(
        "*Findings*\n\n1. The claim drifts\n- **Direction:** two moves:\n"
        "1. narrow the claim\n2. cut the aside\n  1. indented too\n"
        "2. The ending repeats\n- **Tier:** could\n2. A repeated number\n",
        [])["findings"]
    check("a numbered list inside a finding is part of it; findings are "
          "numbered by position",
          [(f["n"], f["title"]) for f in found]
          == [(1, "The claim drifts"), (2, "The ending repeats")], found)
    # The shape a claude-headless letter came back in (Rebirth, 2026-11-29):
    # "**F1. …**" headings, whose numbered sub-lists are indented. Only F1
    # was stored, titled from F2's sub-list, and nine findings were lost.
    shaped = workflow_page.parse_letter(
        "## Findings\n\n**F1. The objections are never met.**\n"
        "- **Where:** the whole essay.\n- **Direction:** add a section.\n"
        "  - Add four:\n    - (a) the strongest.\n- **Tier:** must.\n\n"
        "**F2. History survives in two senses.**\n"
        "- **What is wrong:** \"Survives\" means two things here:\n"
        "  1. It is a fact that the caterpillar lived.\n"
        "  2. A trajectory goes on choosing.\n- **Tier:** must.\n\n"
        "**F3. Too few cases.**\n- **Tier:** should.\n\n## Keep\n- a line\n",
        [])["findings"]
    check("findings headed **F1.** are each a finding, sub-lists included",
          [(f["n"], f["title"], f["tier"]) for f in shaped]
          == [(1, "The objections are never met.", "must"),
              (2, "History survives in two senses.", "must"),
              (3, "Too few cases.", "should")]
          and "caterpillar" in shaped[1]["what"] + shaped[1]["text"], shaped)


def test_letter_drafting_is_atomic_and_scoped() -> None:
    with world() as (ws, _root):
        iid = call(ws, "start", essay="one", kind="refine")["id"]
        raises(lambda: call(ws, "accept_letter", id=iid), "not letter")
        call(ws, "advance", id=iid)
        raises(lambda: call(ws, "accept_letter", id=iid), "write the letter first")
        FAKE.letter = ("*Findings*\n\n1. First\n- **Tier:** must\n\n"
                       "2. Second\n- **Tier:** should\n\n"
                       "2. Third, numbered again\n- **Tier:** could\n")
        try:
            v = call(ws, "letter", id=iid)
        finally:
            FAKE.letter = LETTER
        check("a repeated number in the reply does not break the letter",
              [f["item"] for f in v["letter"]["findings"]] == ["F1", "F2", "F3"]
              and v["letter"]["drafted"], v["letter"]["findings"])
        for item in ("F1", "F2", "F3"):
            call(ws, "finding", id=iid, item=item, verdict="accept")
        call(ws, "advance", id=iid)
        # The letter is discussed from the letter step to the filters (the
        # owner's design of 2026-11-26 for revising the letter, quoted at
        # core.LETTER_STEPS); the reply is recorded at the letter step.
        call(ws, "letter_reply", id=iid, text="one more thing")
        check("a reply at construction is a letter turn, not a walk turn",
              [t["step"] for t in call(ws, "instance", id=iid)["turns"]
               if t["action"] == "reply"] == ["letter"])
        raises(lambda: call(ws, "recommend", id=iid), "start step")
        check("a reply or a recommendation at construction does not open its gate",
              call(ws, "instance", id=iid)["gate"] is not None)
        raises(lambda: call(ws, "act", id=iid, label="zzz", action="reject"),
               "no unit")
        raises(lambda: call(ws, "act", id=iid, label="p1", action="reject"),
               "no proposal")
        call(ws, "propose", id=iid)
        call(ws, "act", id=iid, label="p1", action="edit", text="Mine.")
        raises(lambda: call(ws, "act", id=iid, label="p1", action="accept"),
               "no proposal waiting")
        v = call(ws, "instance", id=iid)
        check("a stale accept never replaces the author's own text",
              v["walk"]["units"][0]["text"] == "Mine.")
        raises(lambda: call(ws, "propose", id=iid, label="p1"), "reopen")


def test_unit_switch_keeps_rulings() -> None:
    with world() as (ws, _root):
        iid = call(ws, "start", essay="preface", kind="refine")["id"]
        call(ws, "skip", id=iid, reason="No letter for the preface.", to="construction")
        call(ws, "propose", id=iid)
        raises(lambda: call(ws, "unit", id=iid, unit="section", reason="bigger"),
               "rule the open form")
        call(ws, "act", id=iid, label="p1", action="edit", text="Why this book, plainly.")
        v = call(ws, "unit", id=iid, mode="beats", reason="build it by beats")
        w = v["walk"]
        check("after a switch, earlier rulings are shown and carried forward",
              w["mode"] == "beats" and w["earlier"][0]["label"] == "p1"
              and w["base"].strip().endswith("Why this book, plainly."), w)
        call(ws, "propose", id=iid)  # b1:plan
        check("the engine is sent the kept text, not the file",
              "Why this book, plainly." in FAKE.contexts[-1]["essay"]
              and "Why this book.\n" not in FAKE.contexts[-1]["essay"])


def test_session_ref_and_workspace() -> None:
    with world() as (ws, _root):
        iid = call(ws, "start", essay="one", kind="refine")["id"]
        v = call(ws, "recommend", id=iid)
        ref = v["instance"]["engine_state"].get("session_ref")
        check("the engine's session ref is kept on the instance with its turn",
              ref == FAKE.session_ref and ref, v["instance"]["engine_state"])
        call(ws, "recommend", id=iid)
        check("the next send resumes from it",
              FAKE.contexts[-1]["instance"]["engine_state"]["session_ref"] == ref)
        check("a real engine finds the page's workspace and book",
              FAKE.books[-1] == (ws, "MS"), FAKE.books[-1])


def test_beats_end_and_new_essay_filters() -> None:
    with world() as (ws, _root):
        iid = call(ws, "start", essay="three", kind="new")["id"]
        call(ws, "advance", id=iid)
        call(ws, "accept_letter", id=iid)
        call(ws, "advance", id=iid)
        call(ws, "propose", id=iid)
        call(ws, "act", id=iid, label="b1:plan", action="accept")
        for k in (1, 2):
            call(ws, "propose", id=iid)
            call(ws, "act", id=iid, label=f"b1:p{k}", action="accept")
        v = call(ws, "propose", id=iid)  # p3: nothing more to write
        w = v["walk"]
        check("a paragraph with nothing more to write completes the beat",
              w["next"] is None and w["beat_open"], w)
        check("beat by beat waits for the author to conclude",
              "conclude the beats" in v["gate"])
        call(ws, "beat_done", id=iid)
        v = call(ws, "conclude", id=iid)
        check("concluded: the walk is at its end", v["walk"]["end"] and v["gate"] is None,
              v["gate"])
        call(ws, "advance", id=iid)
        call(ws, "wrapup", id=iid)
        call(ws, "act", id=iid, label="w:placeholders:1", action="accept")
        call(ws, "act", id=iid, label="w:removed:1", action="reject")
        call(ws, "advance", id=iid)
        call(ws, "filters", id=iid, names=["copyedit"])
        w = call(ws, "instance", id=iid)["walk"]
        check("a new essay's filter walk has the units the beats built",
              [u["before"] for u in w["units"]]
              == ["A drafted paragraph.", "A drafted paragraph."], w["units"])


def test_lint_and_checklist_defaults() -> None:
    with world() as (ws, _root):
        first = call(ws, "start", essay="preface", kind="refine")["id"]
        call(ws, "skip", id=first, reason="Nothing to do this time.", to="done")
        nxt = call(ws, "start", essay="preface", kind="refine")["id"]
        v = call(ws, "skip", id=nxt, reason="Straight to the filters.", to="filters")
        ticks = {p["name"]: p["ticked"] for p in v["checklist"]["passes"]}
        check("a last instance that never chose filters gives the defaults",
              ticks == {"cross-references": True, "concision": True,
                        "audio-friendly": False, "copyedit": True}, ticks)
        call(ws, "filters", id=nxt, names=[])
        v = call(ws, "advance", id=nxt)
        check("lint waits for a run", v["instance"]["step"] == "lint"
              and "lint" in (v["gate"] or ""), v["gate"])
        raises(lambda: call(ws, "advance", id=nxt), "run it")
        v = call(ws, "lint", id=nxt)
        check("lint runs over the essay as it stands and is recorded",
              v["lint"] is not None and "counts" in v["lint"] and v["gate"] is None,
              v["lint"])
        check("done after lint", call(ws, "advance", id=nxt)["instance"]["step"] == "done")


def test_lint_reads_the_file_once_everything_landed() -> None:
    """The owner, 2026-11-28: the lint step "doesn't tell me where the
    errors exist or any way to approve each one". The step embeds the Lint
    view, whose fixes go into the file; so once nothing is waiting to land
    the instance's lint record reads the file too, and agrees with it."""
    from unittest import mock

    from authorlm import lint_page
    from authorlm.workflow import landing

    with world() as (ws, root):
        iid = call(ws, "start", essay="preface", kind="refine")["id"]
        call(ws, "skip", id=iid, reason="Straight to the filters.", to="filters")
        call(ws, "filters", id=iid, names=[])
        call(ws, "advance", id=iid)
        file = call(ws, "instance", id=iid)["instance"]["file"]
        path = root / file
        # A fix made in the Lint view lands in the file: the re-run sees it.
        path.write_text(path.read_text() + "\n\nWhat the miller wanted was a "
                        "shorter road.\n")
        v = call(ws, "lint", id=iid)
        codes = [f["code"] for f in v["lint"]["findings"]]
        check("with nothing waiting to land, lint reads the file itself",
              v["lint"]["source"] == "file" and "what-opener" in codes, v["lint"])
        opener = next(f for f in v["lint"]["findings"] if f["code"] == "what-opener")
        check("and the finding names its line in the file",
              opener.get("line") == path.read_text().split("\n").index(
                  "What the miller wanted was a shorter road.") + 1, opener)
        # An Omit region never reaches the book: lint passes over it.
        path.write_text(path.read_text().replace(
            "What the miller", "[Omit: all]\nWhat the miller") + "[/Omit]\n")
        v = call(ws, "lint", id=iid)
        check("a finding inside [Omit: all] … [/Omit] is not reported",
              "what-opener" not in [f["code"] for f in v["lint"]["findings"]],
              v["lint"])
        path.write_text(path.read_text().replace("[Omit: all]\n", "").replace(
            "[/Omit]\n", ""))
        # "Legitimate use" on the Lint view (its ref is empty for a style check).
        lint_page.ignore(root, lint_page.finding_id("what-opener", file, opener),
                         "what-opener", file, opener["quote"])
        v = call(ws, "lint", id=iid)
        check("a finding marked a legitimate use on the Lint view is left out "
              "of the record and counted",
              "what-opener" not in [f["code"] for f in v["lint"]["findings"]]
              and v["lint"]["ignored"] == 1, v["lint"])
        waiting = {"landed": 0, "waiting": 1, "left": 0, "needs_owner": [],
                   "last": None, "file_changed": False}
        with mock.patch.object(landing, "status", lambda *a, **k: waiting):
            v = call(ws, "lint", id=iid)
        check("while a ruled unit waits to land, lint reads the working text",
              v["lint"]["source"] == "working", v["lint"])
        check("the gate stays satisfied once lint has run", v["gate"] is None, v["gate"])


def test_lint_step_embeds_the_lint_view() -> None:
    """The lint step on the page (Workflows.tsx) is the Filters page's Lint
    view (Lint.tsx) scoped to the essay, over the runs transport App.tsx
    hands it; each finding shows its section and paragraph with the quoted
    words marked, and its actions."""
    src = Path(__file__).resolve().parent.parent / "web" / "audiobook" / "src"
    wf = (src / "Workflows.tsx").read_text(encoding="utf-8")
    lint = (src / "Lint.tsx").read_text(encoding="utf-8")
    app = (src / "App.tsx").read_text(encoding="utf-8")
    check("the lint step mounts the Lint view on the instance's file",
          'import { Lint } from "./Lint"' in wf
          and "<Lint transport={lintTransport}" in wf and "scope={file}" in wf)
    check("and records each run on the instance (the gate)",
          "onRun={record}" in wf and 'transport.request("lint", { id: v.instance.id })' in wf)
    check("App.tsx hands Workflows the runs transport",
          "lintTransport={runsTransport}" in app)
    check("a finding shows its section and paragraph, the words marked",
          "<Where f={current} />" in lint and "<mark>" in lint
          and "f.heading" in lint)
    check("its actions are the Lint view's own",
          all(w in lint for w in ("Legitimate use", "\"Applying…\" : \"Apply\"",
                                  "Accept “{current.word}” for the book",
                                  "Apply on ${short(f)}")))
    check("the scoped view keeps its choices under the essay's own key",
          "authorlm.wf.lint.${manuscript}.${scope}" in lint
          and "authorlm.wf.lintFilter.${manuscript}.${file}" in wf)


def test_estimate() -> None:
    from authorlm.engines import openai_api
    with world() as (ws, _root):
        check("an unbilled engine has no estimate",
              call(ws, "estimate", engine="claude-headless", essay="one")["billed"] is False)
        saved = openai_api.price_usd
        openai_api.price_usd = lambda model, fresh, cached, out: 0.001 * (fresh + out) / 1000
        try:
            e = call(ws, "estimate", engine="openai-api", model="gpt-x", essay="one")
            check("a billed engine shows its estimated cost when chosen",
                  e["billed"] and e["turns"] > 3 and e["total"] == e["per_turn"] * e["turns"]
                  and e["total"] > 0, e)
            iid = call(ws, "start", essay="one", kind="refine")["id"]
            e = call(ws, "estimate", engine="openai-api", model="gpt-x", id=iid)
            check("an instance's estimate reads its standing context",
                  e["billed"] and e["input_per_turn"] > 0, e)
        finally:
            openai_api.price_usd = saved
        e = call(ws, "estimate", engine="openai-api", model="no-such-model-zz", essay="one")
        check("an unknown price is said, never guessed",
              e["total"] is None and "no price" in e["why"], e)


def test_background_turns() -> None:
    """The page's model turns run as jobs (workflow/jobs.py): the request
    returns at once with the job running and its progress; the instance
    is held while it runs; a failed turn is kept as an attempt with its
    error, shown until retried or dismissed; an orphan is reaped."""
    from authorlm import api
    from authorlm.db import ko_fields, now_iso
    from authorlm.workflow import jobs

    def settle(ws, iid):
        """Wait for the instance's latest job (it may end before the
        request's own view is built)."""
        last = jobs.jobs(api.open_db(ws), iid)[-1]
        jobs.wait(last["id"], 10)

    def bg(ws, method, **params):
        return workflow_page.dispatch(method, {"manuscript": "MS", **params},
                                      workspace=ws, background=True)

    with world() as (ws, _root):
        iid = call(ws, "start", essay="one", kind="refine")["id"]
        sent = len(FAKE.sent)
        FAKE.gate = threading.Event()
        try:
            v = bg(ws, "recommend", id=iid)
            job = v["job"]
            check("the request returns at once with the job running",
                  job and job["state"] == "running" and job["method"] == "recommend"
                  and not v["recommendations"]["asked"], job)
            raises(lambda: bg(ws, "list", id=iid, list="aware", essay="two",
                              change="add"), "running on this instance")
            raises(lambda: bg(ws, "recommend", id=iid), "running on this instance")
            v = turn_started(ws, iid)
            check("a reload sees the running job and its progress",
                  v["job"]["state"] == "running"
                  and v["job"]["progress"].get("requests") == 1, v["job"])
        finally:
            FAKE.gate.set()
            FAKE.gate = None
        jobs.wait(job["id"], 10)
        v = call(ws, "instance", id=iid)
        check("a finished job leaves the turn recorded and no job shown",
              v["job"] is None and v["recommendations"]["asked"]
              and len(FAKE.sent) == sent + 1, v["job"])
        msg = FAKE.sent[-1]
        check("Recommend carries the book's essay summaries in the message",
              "The essays of the book, with their summaries:" in msg
              and "- preface.md" in msg and "- one.md" not in msg
              and "Read every summary" not in msg, msg[-600:])
        check("with nothing on the Aware list no summary is called out of date",
              v["summaries"] == {"total": 0, "stale": [], "missing": []},
              v["summaries"])

        FAKE.fail = "claude-headless: the turn ran past 900 s and was stopped"
        try:
            v = bg(ws, "recommend", id=iid)
            settle(ws, iid)
        finally:
            FAKE.fail = None
        v = call(ws, "instance", id=iid)
        check("a failed turn is kept with its error, nothing recorded",
              v["job"]["state"] == "failed" and "ran past 900 s" in v["job"]["error"]
              and len(FAKE.sent) == sent + 1
              and v["job"]["params"] == {}, v["job"])
        check("the failed attempt is listed on the instance",
              len(v["failed_attempts"]) == 1)
        failed_id = v["job"]["id"]
        v = bg(ws, v["job"]["method"], id=iid, **v["job"]["params"])
        settle(ws, iid)
        v = call(ws, "instance", id=iid)
        check("Retry runs it again; the retried turn is recorded",
              v["job"] is None and len(FAKE.sent) == sent + 2, v["job"])
        check("the failed attempt stays in the record",
              [j["id"] for j in v["failed_attempts"]] == [failed_id])

        FAKE.fail = "boom"
        try:
            v = bg(ws, "recommend", id=iid)
            settle(ws, iid)
        finally:
            FAKE.fail = None
        v = call(ws, "job_dismiss", id=iid, job=call(ws, "instance", id=iid)["job"]["id"])
        check("Dismiss hides a failed attempt", v["job"] is None
              and len(v["failed_attempts"]) == 2)

        db = api.open_db(ws)
        db.insert("workflow_jobs", {**ko_fields("wj"), "instance_id": iid,
                                    "method": "letter", "params": "{}",
                                    "state": "running", "error": "", "progress": "{}",
                                    "owner": "999999999:dead", "started_at": now_iso(),
                                    "finished_at": None})
        v = call(ws, "instance", id=iid)
        check("a job whose server is gone is marked interrupted",
              v["job"]["state"] == "failed" and "interrupted" in v["job"]["error"],
              v["job"])

        v = bg(ws, "list", id=iid, list="aware", essay="two", change="add")
        check("a method with no model call still answers at once, in the request",
              v["instance"]["aware"] == ["two.md"])
        check("the start step names the Aware essays whose summary is missing, no others",
              v["summaries"] == {"total": 1, "stale": [], "missing": ["two.md"]},
              v["summaries"])
        bg(ws, "list", id=iid, list="aware", essay="preface", change="add")
        v = bg(ws, "list", id=iid, list="voice", essay="preface", change="add")
        check("an Aware essay also on Voice is sent whole and needs no summary",
              v["summaries"]["missing"] == ["two.md"], v["summaries"])
        from types import SimpleNamespace
        from authorlm import summaries as sums
        saved = sums.rebuild_one, sums.clients
        built: list[str] = []
        sums.clients = lambda config: {k: SimpleNamespace(enabled=True)
                                       for k in ("paragraph", "section", "essay")}
        sums.rebuild_one = lambda db, m, file, llms, echo=None: built.append(file)
        try:
            bg(ws, "summaries", id=iid)
            settle(ws, iid)
        finally:
            sums.rebuild_one, sums.clients = saved
        last = jobs.jobs(api.open_db(ws), iid)[-1]
        check("Bring summaries up to date: only those this workflow reads, as a job",
              last["method"] == "summaries" and last["state"] == "done"
              and built == ["two.md"]
              and last["progress"] == {"done": 1, "total": 1, "last": ""}, last)
        check("act: a redo is a model turn; accept is not",
              workflow_page.is_background("act", {"action": "redo"})
              and not workflow_page.is_background("act", {"action": "accept"}))


def test_brief_edit() -> None:
    """Owner, 2026-11-26, at the start step of wi-7abca47358e0: "should I be
    able to edit the brief and add things there?" The page's `brief`
    method changes it at any step of an open instance, even while a model
    turn runs: that turn keeps the brief it started with, the next turn
    reads the new one. A done instance keeps its brief."""
    from authorlm import api
    from authorlm.workflow import jobs

    def brief_of(ctx):
        return next(b["text"] for b in ctx["standing"] if b["name"] == "author-brief")

    with world() as (ws, _root):
        iid = call(ws, "start", essay="one", kind="refine", brief="First run.")["id"]
        v = call(ws, "brief", id=iid, brief="First run.\n\nMind the recap.")
        check("brief saves at the start step and returns the instance view",
              v["instance"]["brief"] == "First run.\n\nMind the recap."
              and v["decisions"][-1]["kind"] == "brief-change", v["instance"]["brief"])
        raises(lambda: call(ws, "brief", id=iid, brief="First run.\n\nMind the recap."),
               "unchanged")
        FAKE.gate = threading.Event()
        try:
            v = workflow_page.dispatch("recommend", {"manuscript": "MS", "id": iid},
                                       workspace=ws, background=True)
            job = v["job"]
            turn_started(ws, iid)
            v = call(ws, "brief", id=iid, brief="Second thoughts.")
            check("the brief saves while a turn runs; the turn runs on",
                  v["instance"]["brief"] == "Second thoughts."
                  and v["job"]["state"] == "running", v["job"])
        finally:
            FAKE.gate.set()
            FAKE.gate = None
        jobs.wait(job["id"], 10)
        check("the running turn used the brief it started with",
              brief_of(FAKE.contexts[-1]) == "First run.\n\nMind the recap.")
        check("the turn's record left the new brief in place",
              call(ws, "instance", id=iid)["instance"]["brief"] == "Second thoughts.")
        call(ws, "advance", id=iid)
        call(ws, "letter", id=iid)
        check("the next turn reads the new brief",
              brief_of(FAKE.contexts[-1]) == "Second thoughts.")
        call(ws, "skip", id=iid, to="done", reason="Testing the brief.")
        raises(lambda: call(ws, "brief", id=iid, brief="late"), "done")
        db = api.open_db(ws)
        check("a done instance keeps its brief",
              db.one("SELECT brief FROM workflow_instances WHERE id = ?",
                     (iid,))["brief"] == "Second thoughts.")


def test_a_running_job_shows_beside_its_button() -> None:
    """Bringing summaries up to date takes an hour on a book: the start step
    shows a bar where the button was, and Recommend does not say "Asking"
    for a turn that is not its own (owner, 2026-12-04)."""
    wf = (Path(__file__).resolve().parents[1] / "web/audiobook/src/Workflows.tsx").read_text(encoding="utf-8")
    start = wf[wf.index("function StartStep("):]
    check("the start step shows the summaries job's progress",
          'doing === "summaries" && v.job && <JobProgress job={v.job} />' in start)
    check("Recommend says Asking only for its own request or turn, not while another action is out",
          '(asked || doing === "recommend") ? "Asking…"' in start and "setAsked(true)" in start)
    card = wf[wf.index("function JobProgress("):wf.index("function JobCard(")]
    check("the progress has a bar, the essay it is on and the time left",
          "wf-progress-bar" in card and "now ${short(p.last)}" in card and "min left" in card)


def test_brief_card_controls() -> None:
    """The brief card on the page (Workflows.tsx): on every step, an Edit
    button, a roomy textarea with Save and Cancel, the unsaved draft kept
    per instance across a reload, and one line saying a running turn
    keeps the brief it started with."""
    src = Path(__file__).resolve().parents[1] / "web" / "audiobook" / "src"
    wf = (src / "Workflows.tsx").read_text(encoding="utf-8")
    check("the card is drawn once for the instance, outside any step",
          wf.count("<BriefCard ") == 1 and "<BriefCard key={inst.id}" in wf
          and wf.index("<BriefCard key") < wf.index('{shownStep === "start" && <StartStep'))
    check("the start step no longer draws its own read-only brief",
          'StartStep' in wf and "<span>The brief</span></div><p>{inst.brief}</p>" not in wf)
    card = wf[wf.index("function BriefCard"):wf.index("function StartStep")]
    check("Edit opens a roomy textarea with Save and Cancel",
          ">Edit</button>" in card and "<textarea" in card and "rows={Math.min(24, Math.max(8," in card
          and '"Saving…" : "Save"' in card and ">Cancel</button>" in card
          and 'run("brief", { brief: draft })' in card)
    check("no editing on a done instance",
          'const open = inst.step !== "done";' in card and "const editing = open &&" in card)
    check("the unsaved draft is kept per manuscript and instance in localStorage",
          "`authorlm.wf.briefDraft.${manuscript}.${inst.id}`" in card
          and "remember(key, d ??" in card and "authorlm.wf.briefDraft.<ms>.<instance>" in wf)
    check("Save is not held back by a running turn, and says so in one line",
          "disabled={asking || unchanged}" in card
          and "A turn is running: it uses the brief it started with" in card)
    check("a draft is cleared by Save and by Cancel",
          "if (await run(\"brief\", { brief: draft })) setDraft(null);" in card
          and "onClick={() => setDraft(null)}>Cancel" in card)
    check("the method is on the server's list", "brief" in workflow_page.METHODS)


def test_letter_edits() -> None:
    """Owner, 2026-11-26, at the letter step of wi-7abca47358e0: "I noticed
    that the keep section in the letter output cannot be edited. Is there a
    way we can allow that to be edited so that I can change it before we
    move to the next stage? The same applies to a large extent for any of
    the recommendations. So if I can edit the recommendation as well, that
    would be ideal. So I can tweak it in minor ways." The author edits a
    finding (before or after its verdict) and the Keep list at the letter
    step; the model's words stay on the record; construction and every
    later turn work from his version."""
    from authorlm import api

    with world() as (ws, _root):
        iid = _to_letter(ws)
        raises(lambda: call(ws, "keep", id=iid, items=["x"]), "not written")
        call(ws, "letter", id=iid)
        v = call(ws, "finding_edit", id=iid, item="F1",
                 fields={"direction": "narrow the claim to the first case.",
                         "tier": "Should"})
        f1 = v["letter"]["findings"][0]
        check("an edited finding shows the author's words and says it was edited",
              f1["direction"] == "narrow the claim to the first case."
              and f1["tier"] == "should" and f1["edited"] == ["direction", "tier"]
              and f1["original"] == {"direction": "narrow the claim.", "tier": "must"}, f1)
        check("fields the author left alone are the letter's",
              f1["what"] == "it claims more than it shows." and f1["title"] == "The claim drifts")
        raises(lambda: call(ws, "finding_edit", id=iid, item="F1",
                            fields={"direction": "narrow the claim to the first case."}),
               "unchanged")
        raises(lambda: call(ws, "finding_edit", id=iid, item="F1", fields={"colour": "x"}),
               "no field colour")
        raises(lambda: call(ws, "finding_edit", id=iid, item="F1", fields={"tier": "maybe"}),
               "tier is one of")
        raises(lambda: call(ws, "finding_edit", id=iid, item="F1", fields={"title": " "}),
               "keeps a title")
        raises(lambda: call(ws, "finding_edit", id=iid, item="F9", fields={"what": "x"}),
               "no finding 'F9'")
        check("an edited letter is not offered for redraft",
              v["letter"]["redraft"] is False)
        raises(lambda: call(ws, "letter", id=iid), "replace your edits")
        v = call(ws, "keep", id=iid, items=["the first paragraph's plainness",
                                            "  the  closing   image ", ""])
        L = v["letter"]
        check("the Keep list is the author's; the letter's stays beside it",
              L["keep"] == ["the first paragraph's plainness", "the closing image"]
              and L["keep_letter"] == ["the first paragraph's plainness"]
              and L["keep_edited"] is True, L)
        raises(lambda: call(ws, "keep", id=iid, items=L["keep"]), "unchanged")
        v = call(ws, "finding", id=iid, item="F1", verdict="accept", reason="yes")
        v = call(ws, "finding_edit", id=iid, item="F1", fields={"what": "it claims too much."})
        f1 = v["letter"]["findings"][0]
        check("a finding is editable after its verdict, and keeps the verdict",
              f1["verdict"] == "accept" and f1["what"] == "it claims too much."
              and f1["edited"] == ["what", "direction", "tier"], f1)
        v = call(ws, "finding_edit", id=iid, item="F1", fields={"tier": "must"})
        check("a field set back to the letter's words is no longer an edit",
              v["letter"]["findings"][0]["edited"] == ["what", "direction"])
        db = api.open_db(ws)
        events = db.all("SELECT item_id, detail FROM edit_events WHERE event = 'edit' "
                        "ORDER BY at")
        first = json.loads(events[0]["detail"])["fields"]
        check("each edit is on the record with the model's words as its from",
              [e["item_id"] for e in events] == ["F1", "keep", "F1", "F1"]
              and first["direction"] == {"from": "narrow the claim.",
                                         "to": "narrow the claim to the first case."},
              [dict(e) for e in events])
        body = json.loads(db.one("SELECT body FROM devedit_items WHERE item_id = 'F1' "
                                 "AND run = ?", (f"workflow/{iid}",))["body"])
        check("the finding's body keeps the model's fields as written",
              body["direction"] == "narrow the claim." and body["what"]
              == "it claims more than it shows.", body)
        call(ws, "finding", id=iid, item="F2", verdict="defer")
        v = call(ws, "advance", id=iid)
        check("the gate is unchanged by edits", v["instance"]["step"] == "construction")
        # Edits after the letter step are allowed on the letter in force up
        # to the filters (owner's design of 2026-11-26, at core.LETTER_STEPS);
        # test_workflow_revision.py pins that, and that lint declines them.
        call(ws, "propose", id=iid)
        msg = FAKE.sent[-1]
        check("construction's message carries the edited finding in the author's words",
              "it claims too much." in msg and "narrow the claim to the first case." in msg
              and "[as the author edited it]" in msg
              and "it claims more than it shows." not in msg, msg)
        check("construction's message carries the author's Keep list and the notes",
              "Keep (the author's list" in msg and "- the closing image" in msg
              and '"The third": too abstract' in msg, msg)
        turns = FAKE.contexts[-1]["turns"]
        edits = [t for t in turns if t["action"] == "edit" and t["step"] == "letter"]
        check("every later turn's context holds the edits as the author's turns",
              [t["unit_label"] for t in edits] == ["letter:F1", "letter:keep",
                                                    "letter:F1", "letter:F1"]
              and "Direction: narrow the claim to the first case." in edits[0]["author_text"]
              and "- the closing image" in edits[1]["author_text"], edits)
        from authorlm.engines import base
        said = base.rebuild_transcript(turns)
        check("the engine's transcript tells the model of each edit",
              "[edit letter:keep] The author edited the letter's Keep list" in said)


def test_letter_edit_cli() -> None:
    """`authorlm workflow finding` and `keep`: the same edits from the
    command line, with --dry-run writing nothing."""
    with world() as (ws, _root):
        iid = _to_letter(ws)
        call(ws, "letter", id=iid)

        def cli(*argv):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                cli_main(["--workspace", ws, "-m", "MS", "workflow", *argv])
            return out.getvalue()

        out = json.loads(cli("finding", iid, "F1", "--set", "what=too much.",
                             "--dry-run", "--json"))
        check("finding --dry-run says what would change and writes nothing",
              out["would_change"] == ["what"] and out["dry_run"]
              and call(ws, "instance", id=iid)["letter"]["findings"][0]["edited"] == [],
              out)
        out = json.loads(cli("finding", iid, "F1", "--set", "what=too much.",
                             "--set", "direction=cut it", "--json"))
        check("finding --set edits the fields and the board carries next",
              out["what"] == "too much." and out["edited"] == ["what", "direction"]
              and out["next"].startswith("authorlm workflow show"), out)
        try:
            cli("finding", iid, "F1", "--set", "colour=red")
            raise AssertionError("expected exit")
        except SystemExit as err:
            check("an unknown field exits 1 naming the fields",
                  "no field colour" in str(err.code) and "direction" in str(err.code))
        with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False) as fh:
            fh.write("- the plain opening\n\n- the closing image\n")
        out = json.loads(cli("keep", iid, "--file", fh.name, "--dry-run", "--json"))
        check("keep --dry-run shows the proposed list and writes nothing",
              out["proposed"] == ["the plain opening", "the closing image"]
              and out["edited"] is False, out)
        out = json.loads(cli("keep", iid, "--file", fh.name, "--json"))
        os.unlink(fh.name)
        check("keep --file replaces the list",
              out["keep"] == ["the plain opening", "the closing image"] and out["edited"], out)
        out = cli("keep", iid, "--item", "only this")
        check("keep --item replaces it again; the board prints the list",
              "- only this" in out and "your list, 1 item" in out, out)
        out = cli("keep", iid)
        check("keep without a change is read-only and shows the list", "- only this" in out)
        help_text = io.StringIO()
        with contextlib.redirect_stdout(help_text), contextlib.suppress(SystemExit):
            cli_main(["workflow", "finding", "--help"])
        check("the verbs carry an example", "example: authorlm workflow finding"
              in help_text.getvalue())


def test_letter_edit_controls() -> None:
    """The letter step on the page (Workflows.tsx): an Edit control on each
    finding and on the Keep card, Save and Cancel, phone-sized textareas,
    the drafts kept per instance (and finding) across a reload, an edited
    mark with the letter's own words a tap away, and the verdict buttons
    still there."""
    src = Path(__file__).resolve().parents[1] / "web" / "audiobook" / "src"
    wf = (src / "Workflows.tsx").read_text(encoding="utf-8")
    css = (src / "styles.css").read_text(encoding="utf-8")
    keep = wf[wf.index("function KeepCard"):wf.index("const FIELDS")]
    card = wf[wf.index("function FindingCard"):wf.index("function LetterStep")]
    check("Keep: Edit, one textarea per item, remove and add, Save and Cancel",
          ">Edit</button>" in keep and "<textarea" in keep and "Remove keep item" in keep
          and "+ Add an item" in keep and 'run("keep", { items: clean })' in keep
          and ">Cancel</button>" in keep)
    check("Keep: the draft survives a reload, per manuscript and instance",
          "`authorlm.wf.keepDraft.${manuscript}.${inst}`" in keep
          and "authorlm.wf.keepDraft.<ms>." in wf)
    check("Keep: an edited list is marked, the letter's own list a tap away",
          "L.keep_edited &&" in keep and "The letter's list" in keep)
    check("Finding: Edit opens its fields and tier; Save sends only what changed",
          ">Edit</button>" in card and all(f'["{k}", ' in wf for k in
                                             ("title", "where", "what", "why", "direction"))
          and '["must", "should", "could"]' in card
          and 'run("finding_edit", { item: f.item, fields: changed })' in card
          and ">Cancel</button>" in card)
    check("Finding: the draft survives a reload, per instance and finding",
          "`authorlm.wf.findingDraft.${manuscript}.${inst}.${f.item}`" in card)
    check("Finding: an edited one is marked, the letter's words a tap away",
          'className="wf-edited"' in card and "The letter's words" in card)
    check("Finding: the verdict buttons stay",
          'run("finding", { item: f.item, verdict, reason })' in card)
    # Was "only while the letter step is open"; the owner's design of
    # 2026-11-26 for revising the letter (core.LETTER_STEPS) opens the letter
    # in force from the letter step to the filters.
    check("edits only while the letter in force is open (letter to filters)",
          "const editing = here && draft !== null" in keep
          and "const editing = here && draft !== null" in card
          and "const here = LETTER_STEPS.includes(v.instance.step);" in wf
          and 'const LETTER_STEPS = ["letter", "construction", "wrapup", "filters"];' in wf)
    check("phone: 16px text in the editors, 40px+ targets",
          "font-size:16px" in css[css.index(".wf-finding-edit textarea"):]
          and ".wf-keep-item .wf-x{min-width:40px;min-height:40px" in css)
    check("the methods are on the server's list",
          "finding_edit" in workflow_page.METHODS and "keep" in workflow_page.METHODS)


def test_http_route() -> None:
    with world() as (ws, _root):
        server = ThreadingHTTPServer(("127.0.0.1", 0),
                                     audiobook_server.make_handler(ws, "MS"))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            def post(method, **params):
                req = urllib.request.Request(
                    f"http://127.0.0.1:{server.server_port}/api/workflow",
                    data=json.dumps({"method": method, "params": params}).encode(),
                    headers={"Content-Type": "application/json"})
                try:
                    with urllib.request.urlopen(req) as resp:
                        return resp.status, json.loads(resp.read())
                except urllib.error.HTTPError as err:
                    return err.code, json.loads(err.read())
            status, body = post("overview")
            check("/api/workflow answers on the audiobook server",
                  status == 200 and body["ok"]
                  and body["result"]["manuscript"] == "MS", body)
            status, body = post("skip", id="nope", reason="x")
            check("an unknown instance is a 400 with the reason",
                  status == 400 and "no workflow instance" in body["error"], body)
        finally:
            server.shutdown()
            server.server_close()


def test_phone_navigation_controls() -> None:
    """The owner's ask of 2026-11-26, on a phone screenshot of the Workflows
    view: "The UI is too busy for this pager. Use standard UI controls like
    drop-downs, selection boxes, panels, overlays, menus, etc., to make
    workflows and tasks easily navigable." Pins the controls that answer it
    and that every deep link (#<ms>/workflows:<essay>/<instance>/<step>)
    still parses the same way."""
    src = Path(__file__).resolve().parents[1] / "web" / "audiobook" / "src"
    app = (src / "App.tsx").read_text(encoding="utf-8")
    wf = (src / "Workflows.tsx").read_text(encoding="utf-8")
    css = (src / "styles.css").read_text(encoding="utf-8")
    check("the header has no row of page pills; the view's name opens a menu",
          'className="modes top-nav"' not in app
          and 'className="view-pick" aria-haspopup="menu"' in app
          and 'className="sheet" role="menu"' in app)
    modes = ["chapters", "pron", "devedit", "forms", "runs", "style", "workflows"]
    check("the menu lists every view, Merge with its count, and Audition",
          all(f'["{m}", ' in app for m in modes)
          and 'MODES.filter(([m]) => m !== "comic").map(([m, label, about])' in app
          and 'm === "forms" && formsSummary' in app and "/try-text" in app)
    check("voice and volume sit in a popover behind the speaker button",
          'aria-label="Voice and volume" aria-haspopup="dialog"' in app
          and app.index("<VolumeSlider />") > app.index('className="popover"')
          and "<WorkflowVoicePicker manuscript={ms} />" in app)
    check("the manuscript is a drop-down in the bar; the title is not a line of its own",
          'className="ms-pick"' in app and "<h1" not in app)
    check("Escape closes the menu and the popover",
          'e.key === "Escape") { setMenuOpen(false); setSoundOpen(false)' in app)
    check("the edit box keeps Reject one click away; Cancel only closes it",
          "Reject stays one click away while editing" in wf
          and "Cancel (close this box)" in wf)
    check("the page shows the Also edit list",
          'edit: "Also edit' in wf and '"aware", "edit", "sources"] as const' in wf)
    check("the page shows the Sources list, offering the drafts",
          'sources: "Sources' in wf and 'which === "sources" ? v.drafts' in wf)
    check("the essays are one drop-down, grouped in progress, done, not started",
          'aria-label="Essay"' in wf and 'className="wf-essays"' not in wf
          and wf.index('label="In progress"') < wf.index('label="Done"')
          < wf.index('label="Not started"'))
    check("with no essay chosen, each workflow under way is one tap to continue",
          '!route.essay && inProgress.length > 0' in wf and "Continue {short(e.file)}" in wf)
    check("the instance and the step are drop-downs; unreached steps disabled",
          'aria-label="Workflow instance"' in wf and 'aria-label="Step"' in wf
          and "disabled={!reached}" in wf and 'className="devedit-tabs wf-steps"' not in wf)
    check("starting a workflow is a panel, open when the essay has none",
          '<details className="wf-start"' in wf and "open={startOpen}" in wf
          and ">Start workflow</button>" in wf)
    check("the usage line is behind a Usage panel, not always on screen",
          '<details className="wf-usage">' in wf and "<summary>Usage</summary>" in wf
          and 'className="card-head"><span>Workflows</span>' not in wf)
    check("the removed classes left the stylesheet; the new ones are styled",
          ".wf-essays" not in css and ".top-nav" not in css
          and ".sheet-item" in css and ".popover" in css and ".wf-nav" in css)
    # The route the hash carries is unchanged, so old links open the same place.
    check("deep links still parse to essay, instance and step",
          'const [essay = "", instance = "", step = ""] = (item || "").split("/");' in wf
          and 'h.startsWith("workflows:")' in app and "item: h.slice(10)" in app)


def test_walk_choice_before_construction() -> None:
    """Owner, 2026-11-26, at the letter step: "I didn't see any option to
    change from the default to section by section in the UI." The page's
    walk drop-down sends mode and unit together with the reason "chosen
    before construction" at the start and letter steps (the server asks
    for a reason once the instance has turns: core._needs_reason); mid-
    construction the author's own reason is required."""
    with world() as (ws, _root):
        iid = _to_letter(ws)
        call(ws, "letter", id=iid)  # a model turn: a reason is now required
        raises(lambda: call(ws, "unit", id=iid, phase="construction",
                            mode="apply-findings", unit="section"), "reason")
        v = call(ws, "unit", id=iid, phase="construction", mode="apply-findings",
                 unit="section", reason="chosen before construction")
        check("at the letter: apply the findings, section by section, is saved",
              (v["instance"]["construction_mode"], v["instance"]["unit"])
              == ("apply-findings", "section")
              and v["decisions"][-1]["kind"] == "unit-switch"
              and v["decisions"][-1]["reason"] == "chosen before construction",
              v["decisions"][-1])
        v = call(ws, "unit", id=iid, phase="construction", mode="beats",
                 unit="paragraph", reason="chosen before construction")
        check("mode and unit change together in one choice",
              (v["instance"]["construction_mode"], v["instance"]["unit"])
              == ("beats", "paragraph"))
        call(ws, "finding", id=iid, item="F1", verdict="accept")
        call(ws, "finding", id=iid, item="F2", verdict="defer")
        v = call(ws, "advance", id=iid)
        check("construction walks as chosen at the letter",
              v["walk"]["mode"] == "beats", v["walk"]["mode"])
        raises(lambda: call(ws, "unit", id=iid, phase="construction",
                            mode="apply-findings", unit="paragraph", reason=""),
               "reason")
        new = call(ws, "start", essay="three", kind="new")["id"]
        raises(lambda: call(ws, "unit", id=new, mode="apply-findings",
                            unit="paragraph"), "beat by beat")


def test_walk_choice_controls() -> None:
    """The walk drop-down on the page (Workflows.tsx): beside the On-to
    button at the start, letter and construction steps; four plain labels
    mapped to construction_mode × unit; only the beats ones for a new
    essay; saved at once before construction with the automatic reason,
    and behind a reason box mid-construction; the same plain words in the
    switch panel and the instance header."""
    src = Path(__file__).resolve().parents[1] / "web" / "audiobook" / "src"
    wf = (src / "Workflows.tsx").read_text(encoding="utf-8")
    walks = wf[wf.index("const WALKS"):wf.index("const MODE_WORDS")]
    want = [("apply-findings", "paragraph", "Apply the findings, paragraph by paragraph"),
            ("apply-findings", "section", "Apply the findings, section by section"),
            ("beats", "section", "Rebuild section by section: plan each section, then write it whole"),
            ("beats", "paragraph", "Rebuild section by section: plan each section, "
                                   "then write it paragraph by paragraph")]
    check("four plain labels, each mapped to its mode and unit",
          all(f'{{ mode: "{m}", unit: "{u}", label: "{lab}" }}' in walks for m, u, lab in want))
    choice = wf[wf.index("function WalkChoice"):wf.index("const money")]
    check("a new essay is offered only the rebuild (beats) walks",
          '(inst.kind !== "new" || w.mode === "beats")' in choice)
    check("before construction a choice saves at once with the automatic reason",
          'const BEFORE_CONSTRUCTION = "chosen before construction";' in wf
          and "await choose(mode, unit, BEFORE_CONSTRUCTION)" in choice
          and 'run("unit", { phase: "construction", mode, unit, reason: why })' in choice)
    check("mid-construction a reason box holds the switch until there is a reason",
          'const mid = inst.step === "construction";' in choice
          and "if (mid) { setPending({ mode, unit }); return; }" in choice
          and "disabled={busy || !reason.trim()}" in choice and ">Cancel</button>" in choice)
    gate = wf[wf.index('<div className="wf-gate">'):wf.index('className="wf-start"')]
    check("the control sits beside the On-to button at start, letter and construction, until construction's walk ends",
          '(["start", "letter"].includes(inst.step) || (inst.step === "construction" && !view.walk?.end))' in gate
          and "<WalkChoice " in gate and gate.index("On to ${STEP_WORDS") < gate.index("<WalkChoice "))
    check("the instance header uses the plain label",
          "{walkLabel(inst.construction_mode, inst.unit)}" in wf
          and "{inst.construction_mode}, by {inst.unit}" not in wf)
    check("the switch panel shows plain words, not the raw values",
          "{UNIT_WORDS[u] || u}</option>" in wf and "{MODE_WORDS[u] || u}</option>" in wf
          and "<option value=\"\">construction mode…</option>" not in wf)
    check("the choice is the server's; nothing in browser storage",
          "remember(" not in choice and "recall(" not in choice)


def test_walk_goes_on_past_a_passed_unit() -> None:
    """A unit with no change passes without stopping: one propose works
    on to the next unit, so it waits for the author with no button."""
    with world() as (ws, root):
        iid = _to_construction(ws)
        FAKE.queue.append({"text": "nothing to change", "reason": "",
                           "proposed": ""})
        n = len(FAKE.sent)
        v = call(ws, "propose", id=iid)
        units = v["walk"]["units"]
        check("p1 passed and p2 was proposed in the same call",
              units[0]["state"] == "passed" and units[1]["state"] == "pending"
              and units[1]["form"]["proposed"] == "A tightened paragraph."
              and len(FAKE.sent) == n + 2, [u["state"] for u in units])
        check("the walk stops at the unit waiting for the author",
              units[2]["state"] == "open", units[2])
        call(ws, "act", id=iid, label="p2", action="accept")
        v = call(ws, "propose", id=iid)
        check("a pass at the essay's end stops the walk",
              v["walk"]["units"][2]["state"] == "passed"
              and v["walk"]["next"] is None)


def test_discuss_a_unit() -> None:
    """The owner, 2026-11-27: "there is no way to interact with the engine
    as I did here in the chat. We need to build that in." A beat's plan, a
    paragraph, a wrap-up item and a filter unit can each be discussed: a
    question gets words, the thread is on the record and in the later
    turns, the proposal stays, and "Redo with this discussion" hands the
    thread to the redo. (A change request revises the form:
    test_discussion_revises_the_form.)"""
    with world() as (ws, _root):
        iid = call(ws, "start", essay="three", kind="new", brief="a new essay")["id"]
        call(ws, "advance", id=iid)
        call(ws, "accept_letter", id=iid)
        call(ws, "advance", id=iid)
        call(ws, "propose", id=iid)
        before = call(ws, "instance", id=iid)["walk"]["units"][0]
        raises(lambda: call(ws, "discuss", id=iid, label="b1:plan", text="  "),
               "say something")
        raises(lambda: call(ws, "discuss", id=iid, label="b9:plan", text="hm"),
               "no unit")
        v = call(ws, "discuss", id=iid, label="b1:plan",
                 text="Should the objection come before the example?")
        u = v["walk"]["units"][0]
        check("the engine is asked to talk, not to propose",
              FAKE.sent[-1].startswith("The author is discussing b1:plan")
              and "Section 1 states the problem." in FAKE.sent[-1]
              and "Should the objection come before the example?" in FAKE.sent[-1])
        check("the exchange is under the unit, the author's words and the reply",
              len(u["thread"]) == 1
              and u["thread"][0]["author"] == "Should the objection come before the example?"
              and u["thread"][0]["reply"].startswith("on that: "), u["thread"])
        check("the proposal is unchanged: same form, still waiting",
              u["state"] == "pending" and u["form"] == before["form"]
              and u["turns"] == before["turns"], (u, before))
        turns = call(ws, "instance", id=iid)["turns"]
        check("the thread is recorded on the instance as a discuss turn",
              turns[-1]["action"] == "discuss" and turns[-1]["unit_label"] == "b1:plan"
              and turns[-1]["proposed"] == "")
        v = call(ws, "act", id=iid, label="b1:plan", action="redo",
                 with_discussion=True)
        check("Redo with this discussion folds the thread into the redo",
              FAKE.sent[-1].startswith("Redo b1:plan.")
              and "his word stands" in FAKE.sent[-1]
              and "The author: Should the objection come before the example?"
              in FAKE.sent[-1], FAKE.sent[-1])
        check("the later turns see the discussion in the session",
              any(t["action"] == "discuss" for t in FAKE.contexts[-1]["turns"]))
        u = v["walk"]["units"][0]
        check("the redo is a new form; the thread stays",
              u["state"] == "pending" and u["form"]["proposed"] == "A shorter second."
              and len(u["thread"]) == 1)
        raises(lambda: call(ws, "act", id=iid, label="b1:plan", action="redo",
                            with_discussion=True), "no discussion since")
        v = call(ws, "act", id=iid, label="b1:plan", action="accept")
        check("ruling still works after a discussion",
              v["walk"]["units"][0]["state"] == "accepted")

    with world() as (ws, _root):
        iid = _to_construction(ws)
        call(ws, "propose", id=iid)
        v = call(ws, "discuss", id=iid, label="p1", text="Too tight?")
        check("a paragraph is discussed the same way",
              v["walk"]["units"][0]["thread"][0]["author"] == "Too tight?"
              and v["walk"]["units"][0]["state"] == "pending")
        call(ws, "act", id=iid, label="p1", action="accept")
        call(ws, "skip", id=iid, reason="The rest is fine.")
        v = call(ws, "wrapup", id=iid)
        v = call(ws, "discuss", id=iid, label="w:placeholders:1", text="Which date?")
        item = v["wrapup"]["items"][1]
        check("a wrap-up item is discussed; it stays waiting",
              item["thread"][0]["author"] == "Which date?" and item["state"] == "pending",
              item)
        call(ws, "act", id=iid, label="w:placeholders:1", action="accept")
        call(ws, "act", id=iid, label="w:removed:1", action="reject")
        call(ws, "advance", id=iid)
        call(ws, "filters", id=iid, names=["copyedit"])
        call(ws, "propose", id=iid)
        v = call(ws, "discuss", id=iid, label="p1", text="Keep the comma?")
        u = v["walk"]["units"][0]
        check("a filter unit is discussed; its thread is its own, not construction's",
              [d["author"] for d in u["thread"]] == ["Keep the comma?"]
              and u["state"] == "pending", u)


def _units(v: dict) -> dict:
    return {u["label"]: u for u in v["walk"]["units"]}


def _items(v: dict) -> dict:
    return {u["label"]: u for u in v["wrapup"]["items"]}


def test_discussion_revises_the_form() -> None:
    """The owner, 2026-11-28: "can we suggest a form if the discussion
    point I make indicates I'm asking for a new form or changes to the
    proposed form?" The engine decides: a change request comes back with
    a revised form, in the shape the unit's step uses, and it replaces the
    waiting form; a question is words only; "Back to the previous
    proposal" restores the replaced form, recorded; nothing is lost. A
    beat's plan, a paragraph, wrap-up items and a filter unit each."""
    with world() as (ws, _root):
        iid = call(ws, "start", essay="three", kind="new", brief="a new essay")["id"]
        call(ws, "advance", id=iid)
        call(ws, "accept_letter", id=iid)
        call(ws, "advance", id=iid)
        old = call(ws, "propose", id=iid)
        old = call(ws, "instance", id=iid)["walk"]["units"][0]["form"]
        FAKE.queue.append({"text": "I have revised the proposal: the objection first.",
                           "reason": "objection first, as he asks",
                           "proposed": "Objection, then example."})
        v = call(ws, "discuss", id=iid, label="b1:plan",
                 text="Put the objection before the example.")
        u = _units(v)["b1:plan"]
        sent = FAKE.sent[-1]
        check("the engine is told to decide, and the shape of a plan's form",
              "Decide what his message is" in sent and "`placement`" in sent
              and "only asks a question" in sent and "Section 1 states the problem." in sent,
              sent)
        check("a change request: the revised form replaces the waiting one",
              u["state"] == "pending" and u["form"]["proposed"] == "Objection, then example."
              and u["form"]["reason"] == "objection first, as he asks"
              and u["form"]["previous"]["seq"] == old["seq"]
              and u["form"]["previous"]["proposed"] == "Section 1 states the problem.", u)
        check("the engine's words say which it did, marked in the thread",
              u["thread"][-1]["reply"].startswith("I have revised the proposal")
              and u["thread"][-1]["revised"] is True, u["thread"])
        FAKE.queue.append({"text": "The proposal stands: the example needs the objection.",
                           "reason": ""})
        v = call(ws, "discuss", id=iid, label="b1:plan", text="Why the objection first?")
        u2 = _units(v)["b1:plan"]
        check("a question: words only, the form stays",
              u2["form"] == u["form"] and u2["thread"][-1]["revised"] is False
              and len(u2["thread"]) == 2, u2)
        v = call(ws, "act", id=iid, label="b1:plan", action="restore")
        u = _units(v)["b1:plan"]
        check("back to the previous proposal restores the old form",
              u["state"] == "pending" and u["form"]["proposed"] == "Section 1 states the problem."
              and u["form"]["reason"] == old["reason"]
              and u["form"]["restored"] == old["seq"] and "previous" not in u["form"], u)
        from authorlm import api
        from authorlm.workflow import core
        db = api.open_db(ws)
        m = api.get_manuscript(db, "MS")
        turns = core.turns(db, core.get_instance(db, m, iid))
        rev = next(t for t in turns if t["action"] == "discuss" and t["edits"].get("revises"))
        back = turns[-1]
        check("both forms stay on the record: the discussion's and the restore",
              rev["proposed"] == "Objection, then example."
              and rev["edits"]["revises"]["proposed"] == "Section 1 states the problem."
              and back["action"] == "restore" and back["engine"] == ""
              and back["edits"]["replaces"] == rev["seq"]
              and back["edits"]["form"]["seq"] == old["seq"], back)
        raises(lambda: call(ws, "act", id=iid, label="b1:plan", action="restore"),
               "no earlier proposal")
        v = call(ws, "act", id=iid, label="b1:plan", action="accept")
        check("the restored form is ruled like any form",
              _units(v)["b1:plan"]["state"] == "accepted")
        # A ruled unit is not revised by a discussion: a proposal stays words.
        FAKE.queue.append({"text": "Yes.", "proposed": "Something else."})
        v = call(ws, "discuss", id=iid, label="b1:plan", text="Rewrite it?")
        u = _units(v)["b1:plan"]
        check("a ruled unit keeps its ruling; the proposal is in the words",
              u["state"] == "accepted" and not u["thread"][-1]["revised"]
              and "once it is reopened:\n\nSomething else." in u["thread"][-1]["reply"]
              and "not waiting for a ruling" in FAKE.sent[-1], u)

    with world() as (ws, _root):
        iid = _to_construction(ws)
        call(ws, "propose", id=iid)
        FAKE.queue.append({"text": "I have revised the proposal.", "reason": "his word",
                           "changes": [{"kind": "replace", "original": "The first",
                                        "text": "The very first"}]})
        v = call(ws, "discuss", id=iid, label="p1", text="Only change the opening.")
        u = _units(v)["p1"]
        check("a paragraph: the revised form comes as changes (CHANGES_HOW)",
              "`changes`" in FAKE.sent[-1] and u["state"] == "pending"
              and u["form"]["changes"][0]["text"] == "The very first"
              and u["form"]["previous"]["proposed"] == "A tightened paragraph.", u)
        v = call(ws, "act", id=iid, label="p1", action="restore")
        check("back: the tightened paragraph waits again",
              _units(v)["p1"]["form"]["proposed"] == "A tightened paragraph.")
        FAKE.queue.append({"text": "I have revised the proposal.", "reason": "his word",
                           "changes": [{"kind": "replace", "original": "The first",
                                        "text": "The very first"}]})
        v = call(ws, "discuss", id=iid, label="p1", text="Only change the opening.")
        check("discussed again, the previous is the restored form",
              _units(v)["p1"]["form"]["previous"]["proposed"] == "A tightened paragraph.")
        v = call(ws, "act", id=iid, label="p1", action="accept")
        check("accepted, the discussion's changes are in the working text",
              "The very first paragraph." in v["walk"]["text"], v["walk"]["text"][:200])
        call(ws, "skip", id=iid, reason="The rest is fine.")
        call(ws, "wrapup", id=iid)
        FAKE.queue.append({"text": "I have revised the proposal.", "reason": "1991, he says",
                           "proposed": "In 1991"})
        v = call(ws, "discuss", id=iid, label="w:placeholders:1", text="It was 1991.")
        it = _items(v)["w:placeholders:1"]
        check("a wrap-up item: the revised proposal replaces the wrap-up's",
              "item's revised proposal" in FAKE.sent[-1]
              and it["state"] == "pending" and it["form"]["proposed"] == "In 1991"
              and it["form"]["previous"]["proposed"] == "In 1990", it)
        v = call(ws, "act", id=iid, label="w:placeholders:1", action="restore")
        check("back: the wrap-up's own proposal again",
              _items(v)["w:placeholders:1"]["form"]["proposed"] == "In 1990")
        FAKE.queue.append({"text": "I have revised the proposal.", "reason": "keep a line",
                           "proposed": "A short story."})
        v = call(ws, "discuss", id=iid, label="w:removed:1", text="Keep one line of it.")
        check("an item with no proposal gets one",
              _items(v)["w:removed:1"]["state"] == "pending")
        v = call(ws, "act", id=iid, label="w:removed:1", action="restore")
        check("and back, it is open as it was",
              _items(v)["w:removed:1"]["state"] == "open", _items(v)["w:removed:1"])
        call(ws, "act", id=iid, label="w:placeholders:1", action="accept")
        call(ws, "act", id=iid, label="w:removed:1", action="reject")
        call(ws, "advance", id=iid)
        call(ws, "filters", id=iid, names=["copyedit"])
        call(ws, "propose", id=iid)
        before = _units(call(ws, "instance", id=iid))["p1"]["before"]
        word = before.split()[0]
        FAKE.queue.append({"text": "I have revised the proposal.",
                           "reason": "copyedit: as he asks",
                           "changes": [{"kind": "replace", "original": word,
                                        "text": "XX"}]})
        v = call(ws, "discuss", id=iid, label="p1", text="Change the first word.")
        u = _units(v)["p1"]
        check("a filter unit: changes only (FILTER_CHANGES_HOW), one merged form",
              "Leave `proposed` null" in FAKE.sent[-1] and u["state"] == "pending"
              and u["merged"] and u["form"]["proposed"].startswith("XX"), u)
        v = call(ws, "act", id=iid, label="p1", action="restore")
        check("back: the filter's own form again",
              _units(v)["p1"]["form"]["proposed"] == "A tightened paragraph.",
              _units(v)["p1"]["form"])


def test_every_turn_sees_the_verdicts() -> None:
    """The owner's letter question of 2026-11-27 got a reply saying six
    accepted findings had "no decision from you yet" and that edited
    findings' tier "reads '-'": verdicts were never in the engine's
    context, and a letter that put the tier at the end of the title gave
    the finding no tier. Every turn now ends with the letter as ruled."""
    letter = ("*Findings*\n\n1. The measure is misdefined. (must)\n"
              "Where: second paragraph\nWhat is wrong: it says three parts.\n"
              "Direction: cut it.\n\n2. The close misstates the question. (should)\n"
              "Where: last paragraph\n\n3. Talks about the book. (could)\n")
    with world() as (ws, _root):
        FAKE.letter = letter
        try:
            iid = _to_letter(ws)
            v = call(ws, "letter", id=iid)
        finally:
            FAKE.letter = LETTER
        f = {x["item"]: x for x in v["letter"]["findings"]}
        check("a title ending (must) gives the finding its tier",
              [f[k]["tier"] for k in ("F1", "F2", "F3")] == ["must", "should", "could"], f)
        call(ws, "finding_edit", id=iid, item="F1", fields={"direction": "Say it once."})
        check("an edit tells the engine the tier, not '-'",
              "Tier: must" in call(ws, "instance", id=iid)["turns"][-1]["author_text"])
        for k in ("F1", "F2"):
            call(ws, "finding", id=iid, item=k, verdict="accept")
        call(ws, "finding", id=iid, item="F3", verdict="reject", reason="not here")
        call(ws, "finding_edit", id=iid, item="F2", fields={"tier": "must"})
        call(ws, "letter_reply", id=iid, text="Have I accepted all of the findings?")
        sent = FAKE.sent[-1]
        check("a letter discussion turn sees every verdict, tier and edit",
              sent.startswith("Have I accepted all of the findings?")
              and "- F1 [must] accepted: The measure is misdefined. (must) "
                  "(edited by the author: direction)" in sent
              and "- F2 [must] accepted: The close misstates the question. (should) "
                  "(edited by the author: tier)" in sent
              and "- F3 [could] rejected (not here): Talks about the book." in sent
              and "no verdict yet" not in sent, sent)
        call(ws, "advance", id=iid)
        call(ws, "propose", id=iid)
        check("a construction turn sees them too",
              "- F3 [could] rejected (not here)" in FAKE.sent[-1])
        call(ws, "discuss", id=iid, label="p1", text="Why this?")
        check("and a unit discussion turn",
              "- F1 [must] accepted" in FAKE.sent[-1])
    with world() as (ws, _root):
        iid = _to_letter(ws)
        call(ws, "letter", id=iid)
        call(ws, "finding", id=iid, item="F1", verdict="accept")
        call(ws, "letter_reply", id=iid, text="Ready?")
        check("an unruled finding is said to have no verdict yet",
              "- F2 [could] no verdict yet" in FAKE.sent[-1], FAKE.sent[-1])


def test_discussion_in_the_background() -> None:
    """The page's path (background jobs): the author's message is on the
    running job at once (the page shows it with "thinking…"), and the reply
    lands in the thread when the job ends."""
    from authorlm.workflow import jobs
    with world() as (ws, _root):
        iid = _to_construction(ws)
        call(ws, "propose", id=iid)
        FAKE.gate = threading.Event()
        try:
            v = workflow_page.dispatch("discuss", {"manuscript": "MS", "id": iid,
                                                   "label": "p1", "text": "Why?"},
                                       workspace=ws, background=True)
            check("the job carries the author's message and the label",
                  v["job"]["method"] == "discuss" and v["job"]["state"] == "running"
                  and v["job"]["params"] == {"label": "p1", "text": "Why?"}, v["job"])
        finally:
            FAKE.gate.set()
            FAKE.gate = None
        jobs.wait(v["job"]["id"], 10)
        v = call(ws, "instance", id=iid)
        check("the reply lands in the unit's thread",
              v["job"] is None and v["walk"]["units"][0]["thread"][0]["author"] == "Why?")
        workflow_page.dispatch("letter_reply", {"manuscript": "MS", "id": iid,
                                                "text": "Is it ready?"},
                               workspace=ws, background=True)
        for thread in list(jobs._LIVE.values()):  # it may already be done
            thread.join(10)
        v = call(ws, "instance", id=iid)
        check("a letter discussion at construction lands in the letter's thread",
              v["letter"]["discussion"][-1]["author"] == "Is it ready?"
              and v["letter"]["discussion"][-1]["reply"])


def test_discussion_and_listen_controls() -> None:
    """The page (Workflows.tsx): a beat's plan offers one quiet Listen, not
    before/reason/after; every unit and the letter have the same discussion
    box, whose message stays on screen from the running job with
    "thinking…" and whose unsent draft survives a reload."""
    src = Path(__file__).resolve().parents[1] / "web" / "audiobook" / "src"
    wf = (src / "Workflows.tsx").read_text(encoding="utf-8")
    form = wf[wf.index("function UnitForm"):wf.index("// ---------------------------------------------------------------- steps")]
    box = wf[wf.index("function Discussion"):wf.index("// ------------------------------------------------------------- unit form")]
    letter = wf[wf.index("function LetterStep"):wf.index("// The letter in force, above the walk")]
    check("a plan's listen bar is one Listen; text units keep before/reason/after",
          'const PLAN_PARTS: [string, string[]][] = [["Listen", ["after"]]];' in wf
          and 'plan={unit.kind === "plan"}' in form
          and '["Before + reason + after", ["before", "reason", "after"]]' in wf)
    check("a part with nothing to read is not shown (no disabled Before)",
          ".filter(([, which]) => which.some(w => words[w][1].trim()))" in wf
          and "disabled={!!busy || !which" not in wf)
    check("every unit form has the discussion box, its thread and its job",
          "<Discussion items={thread} job={job}" in form
          and 'j.method === "discuss" && j.params?.label === unit.label' in form
          and 'run("discuss", { label: unit.label, text })' in form)
    check("Redo with this discussion, and the redo panel's own tick",
          ">\n            Redo with this discussion</button>" in form
          and "with_discussion: true" in form and "with_discussion: withTalk" in form)
    check("the letter's discussion uses the same box",
          "<Discussion items={L.discussion} job={v.job}" in letter
          and 'j.method === "letter_reply"' in letter
          and "setReply(" not in wf)
    check("the sent message stays, from the running job, with thinking… and time",
          'String(ours?.params?.text ?? "")' in box and "thinking… {clock(elapsed)}" in box
          and "Send again" in box)
    check("the draft clears only once the server took it; it survives a reload",
          "if (await send((draft || \"\").trim())) setDraft(\"\")" in box
          and "`authorlm.wf.discuss.${manuscript}.${inst}.${unit.label}`" in form
          and "`authorlm.wf.discuss.${manuscript}.${v.instance.id}.letter`" in letter
          and "authorlm.wf.discuss.\n//   <ms>.<instance>.<label>" in wf)
    check("discuss is a background model turn on the server's list",
          "discuss" in workflow_page.METHODS and "discuss" in workflow_page.MODEL_TURNS)
    check("a form a discussion revised offers Back to the previous proposal",
          "form?.previous &&" in form
          and 'run("act", { label: unit.label, action: "restore" })' in form
          and ">Back to the previous proposal</button>" in form
          and "d.revised &&" in box)


def test_walk_layout_on_the_phone() -> None:
    """The walk's layout (Workflows.tsx, styles.css), phone first (owner:
    "I can understand why I might say rework P3, which would require a
    button, and work P3 if for some reason you didn't do it. But that
    button shows up at the bottom instead of next to or on the same card as
    the P3 paragraph"). Each action sits on the card of the unit it acts
    on; what is not the present work folds; the engine's Markdown is
    formatted; every control is a 44px target."""
    src = Path(__file__).resolve().parents[1] / "web" / "audiobook" / "src"
    wf = (src / "Workflows.tsx").read_text(encoding="utf-8")
    css = (src / "styles.css").read_text(encoding="utf-8")
    lint = (src / "Lint.tsx").read_text(encoding="utf-8")
    form = wf[wf.index("function UnitForm"):wf.index("// ---------------------------------------------------------------- steps")]
    walk = wf[wf.index("function WalkStep"):wf.index("function WrapupStep")]
    check("Work pN is a button on the next unit's own card",
          'work && !(unit.state === "open" && kept) && <button className="pill on" disabled={busy} onClick={work.go}>' in form
          and "work={workOnCard && u.label === w.next ? work : undefined}" in walk)
    check("with that card out of sight, it sits in the current position, before the unworked fold",
          walk.index('className="card devedit-actions wf-walk-next"') < walk.index("not yet worked</span>")
          and "canWork && !workOnCard" in walk)
    card = wf[wf.index("function WalkCard"):wf.index("function WalkStep")]
    check("only the cards that want the owner's action stay open; the rest fold to one line",
          'const needsAction = (u: Unit) => u.state === "pending"' in walk
          and "<WalkCard key={u.label} unit={u} expanded={needsAction(u)}" in walk
          and "if (expanded) return <>{children}</>;" in card)
    check("a card the owner opens stays open after a reload until its unit's state changes",
          "authorlm.wf.unitOpen.${manuscript}.${inst.id}.${inst.step}.${u.label}" in walk
          and "const open = openAt === unit.state;" in card
          and "remember(openKey, at)" in card and "aria-expanded={open}" in card)
    check("the engine's note is on the split paragraph's card, folded, not on each change",
          "authorlm.wf.splitNote." in form and "aria-expanded={noteOpen}" in form
          and "form.text !== parentSaid" in form)
    check("the engine's Markdown is formatted, never shown raw",
          "markdownToHtml(text)" in wf and "<Said text={d.reply} />" in wf
          and "<Said text={w.text} />" in wf)
    check("the lint step names a section without its Markdown marks",
          "export const plainHeading" in lint and "plainHeading(f.heading)" in lint)
    check("the gate says what waits once, in plain words, with the next action as a button",
          "/\\bwaits\\b/i.test(g)" in wf and "function plainGate(" in wf
          and "label: `Go to ${current}`" in wf and "{next.label}</button>" in wf)
    check("the next action at the top writes the letter, shows the wrap-up, jumps to the finding, the checklist or lint",
          'label: "Write the letter"' in wf and 'label: "Show the wrap-up"' in wf
          and "#finding-${L.unruled[0]}" in wf and 'to(".wf-checklist")' in wf and 'to(".wf-lint")' in wf)
    check("the gate never shows the command line or the skip hint",
          "choose the passes below" in wf and "skip with a reason[^;]*$" in wf)
    check("one primary action: Send and Land now are primary only when they are the thing to do",
          'className={`pill${(draft || "").trim() ? " on" : ""}`}' in wf
          and "Landing happens at the step's end anyway, so Land now is plain." in wf)
    check("every control on the page is a 44px target, inputs at 16px",
          ".wf .pill{min-height:44px" in css
          and ".wf .wf-input,.wf .card select{min-height:44px;font-size:16px}" in css
          and ".wf details>summary{min-height:44px" in css)



def test_walk_folds_on_the_phone() -> None:
    """The second phone pass over the walk (Workflows.tsx, styles.css), five
    changes the owner approved ("all"): a split paragraph's repeated reason
    folds, one Listen button opens a menu, the discussion folds behind
    Discuss..., the navigation folds to one line once an instance is open,
    and "Propose this paragraph again" stays on a split paragraph. Every
    open/closed choice is kept in browser storage under authorlm.wf.*."""
    src = Path(__file__).resolve().parents[1] / "web" / "audiobook" / "src"
    wf = (src / "Workflows.tsx").read_text(encoding="utf-8")
    css = (src / "styles.css").read_text(encoding="utf-8")
    form = wf[wf.index("function UnitForm"):wf.index("// ---------------------------------------------------------------- steps")]
    walk = wf[wf.index("function WalkStep"):wf.index("function WrapupStep")]
    listen = wf[wf.index("function ListenBar"):wf.index("// -------------------------------------------------------------- estimate")]
    talk = wf[wf.index("function Discussion"):wf.index("// ------------------------------------------------------------- unit form")]
    page = wf[wf.index("export function Workflows"):]
    check("a change's reason is in full on the first change waiting, one folded line on the others",
          "reasonFull={!u.parent || firstWaiting(u.parent) === u.label}" in walk
          and "find(c => stateOf(c) === \"pending\")" in walk
          and "useOpen(`authorlm.wf.reasonOpen.${manuscript}.${inst}.${unit.label}`, reasonFull)" in form
          and "aria-expanded={reasonOpen}" in form and "plainLine(form.reason)" in form)
    check("a fold follows its default when that moves and no choice is stored",
          "useEffect(() => { setOpen(read()); }, [key, dflt]);" in wf)
    check("one Listen button opens a menu of every listen choice and Stop",
          'aria-haspopup="menu" aria-expanded={menu}' in listen
          and 'parts.map(([label, which]) => <button key={label} role="menuitem"' in listen
          and 'role="menuitem" className="wf-listen-item" onClick={() => { setMenu(false); stop(); }}>■ Stop' in listen
          and "{(playing || !!busy) && <button className=\"pill\" onClick={stop}>■ Stop</button>}" in listen
          and "menuKey={`authorlm.wf.listenMenu.${manuscript}.${inst}.${unit.label}`}" in form
          and listen.count("<button") == 5)
    check("every listen choice is still offered",
          all(f'["{k}"' in wf for k in ("Reason + after", "Before + reason + after", "Before", "Reason", "After")))
    check("the unit's discussion folds behind Discuss..., open once it holds something, with its count",
          "openKey={`authorlm.wf.discussOpen.${manuscript}.${inst}.${unit.label}`}" in form
          and "useOpen(openKey || \"\", items.length > 0 || !!ours || hadDraft)" in talk
          and "const hadDraft = useMemo(() => !!recall(draftKey).trim(), [draftKey]);" in talk
          and "if (openKey && !shown) return" in talk and "Discuss…{items.length ?" in talk)
    check("the letter's discussion has no fold",
          "openKey" not in wf[wf.index("function LetterStep"):wf.index("function LetterInForce")])
    check("once an instance is open the essay, workflow and step drop-downs fold into one line",
          "useOpen(`authorlm.wf.navOpen.${manuscript}`, false)" in page
          and "const navFolded = here && !!inst && !navOpen;" in page
          and 'className="wf-fold wf-nav-line" aria-expanded={!navFolded}' in page
          and "{short(inst.file)} · {inst.kind} #{inst.number} · {STEP_WORDS[shownStep] || shownStep}" in page
          and "{!navFolded && <>" in page
          and page.index("{!navFolded && <>") < page.index('aria-label="Essay"') < page.index('aria-label="Step"') < page.index("</>}"))
    check("the fold's storage hook runs before the page's first early return",
          page.index("authorlm.wf.navOpen.") < page.index("if (!ov) return"))
    check("Propose this paragraph again stays on a split paragraph",
          'run("reopen", { label: unit.label })}>Propose this paragraph again</button>' in form)
    check("the new controls are 44px targets, menu items a list in the card",
          ".wf-listen-item{min-height:44px" in css and ".wf .wf-discuss-open{min-height:44px" in css
          and ".wf .wf-listen .pill{min-height:44px}" in css
          and ".wf-listen-menu{display:flex;flex-direction:column" in css
          and ".wf-nav-line{" in css and "font-size:16px" in css[css.index(".wf-nav-line{"):])


def test_form_text_views() -> None:
    """A unit's form text has three tabs (Workflows.tsx Diff, styles.css):
    Changes (the diff, the default), Final and Original. The choice is kept
    in browser storage per unit under authorlm.wf.textView.*; Changes is
    stored as nothing."""
    src = Path(__file__).resolve().parents[1] / "web" / "audiobook" / "src"
    wf = (src / "Workflows.tsx").read_text(encoding="utf-8")
    css = (src / "styles.css").read_text(encoding="utf-8")
    diff = wf[wf.index("function Diff("):wf.index("// --------------------------------------------------- the form edited in place")]
    key = "viewKey={`authorlm.wf.textView.${manuscript}.${inst}.${unit.label}`}"
    check("three tabs, Changes first", '[["diff", "Changes"], ["final", "Final"], ["original", "Original"]]' in wf)
    check("Changes is the default and is stored as nothing",
          'return r === "final" || r === "original" ? r : "diff";' in diff
          and 'remember(viewKey, v === "diff" ? "" : v)' in diff)
    check("Final shows the new text, Original the old, both clean",
          'shown === "final" ? <p className="devedit-diff wf-diff">{after' in diff
          and 'shown === "original" ? <p className="devedit-diff wf-diff">{before' in diff)
    check("a waiting form and a decided one both get the tabs", wf.count(key) == 2)
    check("a change inside a list of changes keeps the plain diff",
          "<Diff before={before || orig} after={before ? replaced(before, c) : c.text} />" in wf)
    check("the tabs are 44px targets", ".wf-textview-tab{min-height:44px" in css)


def test_untouched_parts_fold_and_the_next_step_is_in_sight() -> None:
    """The author's walk through The Two Trees (2026-12-11; owner: "parts
    of the page that I have not interacted with … minimized to begin with",
    "all of the immediate next steps are always clear"): empty lists fold
    into one line and an essay picked is added at once; the letter's passes
    and notes fold, Revise comes after the findings, and when every finding
    is decided the next step's button is there; the redo box comes before
    the blurbs, which show the last few; the engine's note under a reason
    folds; one reject word; the end of the walk and the chosen filters carry
    their own button or fold; the lint view in a workflow puts Run first
    and shows only this essay's fixes."""
    src = Path(__file__).resolve().parents[1] / "web/audiobook/src"
    wf = (src / "Workflows.tsx").read_text(encoding="utf-8")
    lint = (src / "Lint.tsx").read_text(encoding="utf-8")
    start = wf[wf.index("function StartStep("):wf.index("function useJsonDraft")]
    check("empty lists fold into one line, kept per instance",
          "authorlm.wf.emptyLists.${manuscript}.${inst.id}" in start and "{emptyOpen && LISTS.filter" in start
          and "explicit choice" not in wf)
    check("picking an essay adds it: no Add button on the lists",
          'onChange={e => { if (e.target.value) void run("list"' in start and ">Add</button>" not in start)
    letter = wf[wf.index("function LetterStep("):wf.index("function LetterInForce(")]
    check("the letter's passes and paragraph notes fold; Revise comes after them",
          "<summary className=\"muted\">Passes the letter asks for" in letter
          and "paragraph note(s): construction picks each up" in letter
          and letter.index("Passes the letter asks for") < letter.index("<RevisePanel"))
    check("every finding decided: the next step's button is on the letter",
          'wf-all-decided"><span>All {L.findings.length} findings decided.</span>' in letter
          and 'run("advance", {})' in letter)
    form = wf[wf.index("function UnitForm("):wf.index("function PromoteCard(")]
    check("Redo: the author's words first, the last few blurbs, the rest behind More",
          form.index('aria-label="What to change"') < form.index("wf-blurbs")
          and "visible.slice(0, BLURBS_SHOWN)" in form and "More (${visible.length - BLURBS_SHOWN})…" in form)
    check("the engine's note under a reason folds to one line",
          "form.reason\n          ? <div className=\"wf-note\">" in form)
    check("one reject word: Keep the original, or Reject where there is none",
          "Reject (keep original)" not in wf and "Reject (insert nothing)" not in wf)
    walk = wf[wf.index("function WalkStep("):wf.index("function WrapupStep(")]
    check("the end of the walk carries the button that moves on",
          '{w.end && !v.gate && <button className="pill on"' in walk
          and '{lo >= all.length ? "worked" : "before this one"}' in walk)
    check("chosen filters fold to one line with Change",
          "filter passes chosen:</b>" in wf and "setChanging(true)" in wf)
    check("moving on says it lands the step's changes",
          "landing this step's changes in the story and its Doc tab" in wf and 'doing === "advance"' in wf)
    check("the head card folds how the instance runs into its settings line",
          "— switch, skip a step, or start over</span></summary>" in wf)
    check("the lint view in a workflow: Run first, rules folded, only this essay's fixes",
          "{!scope && <>{rulePicker(" in lint and "Rules: {rules.length} ticked" in lint
          and "const shownLog = scope ? log.filter(b => b.changes.some(c => c.file === scope)) : log;" in lint)


def test_walk_passes_over_what_is_not_prose() -> None:
    """The walk by paragraph passes over an illustration line, a scene
    break and everything inside [Omit]…[/Omit] without the engine, keeping
    every label where it was (the author's walk of The Two Trees,
    2026-12-11: 47 stops for about 25 paragraphs of story). By section
    nothing is skipped: those blocks sit inside a scene."""
    text = ("# T\n\nFirst para.\n\n[Illustration: a hill. | cast: maya]\n\n---\n\n"
            "Second para.\n\n[Omit: all]\n\n**Intent.** A note.\n\n[/Omit]\n\nLast para.\n")
    walk = workflow_page._walk_over(text, "paragraph", "walk", {})
    states = {u["label"]: (u["state"], u.get("skipped", "")) for u in walk["units"]}
    check("prose waits for the engine; the rest has passed, saying why",
          states == {"p1": ("open", ""), "p2": ("passed", "an illustration"),
                     "p3": ("passed", "a scene break"), "p4": ("open", ""),
                     "p5": ("passed", "a note inside [Omit]"),
                     "p6": ("passed", "a note inside [Omit]"),
                     "p7": ("passed", "a note inside [Omit]"), "p8": ("open", "")}, states)
    check("the walk's next unit is prose", walk["next"] == "p1")
    check("a one-block [Omit]…[/Omit] closes itself",
          workflow_page.not_prose(["[Omit: all] x [/Omit]", "Prose."]) == ["a note inside [Omit]", ""])
    sec = workflow_page._walk_over(text, "section", "walk", {})
    check("by section nothing is skipped", not any(u.get("skipped") for u in sec["units"]))


def test_edit_box_and_rewrites() -> None:
    """The Edit… box takes a typed-over selection and select-all itself
    (the browser's DOM after select-all could keep a mark's empty span, and
    the typing landed inside it); Write it fresh strikes the whole original;
    a rewrite (under 40% of the words kept) shows Was and Now whole, and
    opens in Edit… as one pair; the settings line is one span, so it does
    not wrap into two columns on a phone."""
    wf = (Path(__file__).resolve().parents[1] / "web/audiobook/src/Workflows.tsx").read_text(encoding="utf-8")
    check("a selection typed over or deleted goes through the rule",
          'a !== b && (t === "insertText" || t === "insertReplacementText")' in wf
          and 'a !== b && t.startsWith("delete")' in wf)
    check("select all selects the box, not the page", "r.selectNodeContents(el)" in wf)
    check("Write it fresh strikes the original", ">Write it fresh</button>" in wf
          and 'toMarked(diffWords(was, ""))' in wf)
    check("a rewrite shows Was and Now, and edits as one pair",
          "const REWRITE_KEPT = 0.4;" in wf and '<span className="muted">Was: </span>' in wf
          and "editMarks(was, plain)" in wf)
    check("a skipped unit says why", "`skipped: ${unit.skipped}`" in wf)


def main() -> None:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        print(t.__name__)
        t()
    print(f"{PASSED} checks passed")


if __name__ == "__main__":
    main()
