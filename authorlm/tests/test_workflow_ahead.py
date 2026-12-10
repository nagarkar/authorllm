"""The filters draft the next section ahead (issue #563).

The owner waited 10-20 s for each next section at the filters, though
each filter turn was fast (#562). So while he reviews unit N, unit N+1 is
drafted in the background (`workflow_page.draft_ahead`) and becomes its
form once he rules N. These checks pin:

- the draft starts when N's form arrives, one unit ahead only, and is not
  a form while N waits (no unit pending twice);
- ruled, N+1's draft is its form at once; still drafting, `propose` waits
  for it and never proposes N+1 a second time (page and CLI);
- a redo of N, a discussion of N that revises its form or flags a
  principle, or a principle recorded, discards it (a plain question keeps
  it), and it is drafted again only once N settles; a reason that flags a
  principle (Q24) drafts nothing ahead;
- the draft runs in a session of its own: the instance's session is
  never in two turns at once, and its ref is never the draft's;
- the page view and `walk` show it; the page's server asks for it.

Hermetic: the fixture world of test_workflow_page, a fake engine that
tracks sessions; no network, no real engine.
Run: python3 tests/test_workflow_ahead.py
"""
from __future__ import annotations

import re
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_workflow_landing as tl  # noqa: E402  (the fake Doc road)
from test_workflow_drive import cli, cli_exit  # noqa: E402
from test_workflow_filters_fast import state, to_filters  # noqa: E402
from test_workflow_page import FAKE, call, world  # noqa: E402

from authorlm import api, workflow_page  # noqa: E402
from authorlm.engines import base  # noqa: E402
from authorlm.workflow import contract, jobs  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
PASSED = 0


def check(label: str, cond: bool, detail: object = "") -> None:
    global PASSED
    print(f"  [{'ok' if cond else 'FAIL'}] {label}"
          + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        raise AssertionError(label)
    PASSED += 1


class SessionEngine:
    """At the filters: answers each unit by its label and keeps a log of
    every send with the session it ran in (the resumed ref, or a new
    session); records any session in two sends at once. Elsewhere it
    hands the turn to the page tests' fake."""

    name, model = "claude-headless", ""

    def __init__(self) -> None:
        self._local = threading.local()
        self.lock = threading.Lock()
        self.log: list[dict] = []
        self.active: set[str] = set()
        self.overlaps: list[str] = []
        self.gates: dict[str, threading.Event] = {}
        # A redo of a label waits here until the test sets it, so the test
        # sees the redo's job while it runs (an instant reply can finish the
        # job before the page reads it back).
        self.redo_gates: dict[str, threading.Event] = {}
        self.reasons: dict[str, str] = {}
        # A discussion of these labels revises the form; talk_reasons are
        # a words-only reply's reason (a principle flagged there).
        self.revise: set[str] = set()
        self.talk_reasons: dict[str, str] = {}
        self.n = 0

    @property
    def session_ref(self) -> str | None:  # per thread, as core.ask reads it
        return getattr(self._local, "ref", None)

    @session_ref.setter
    def session_ref(self, ref: str | None) -> None:
        self._local.ref = ref

    def send(self, ctx: dict, message: str) -> dict:
        if ctx["instance"]["step"] != "filters":
            out = FAKE.send(ctx, message)
            self.session_ref = FAKE.session_ref
            return out
        ref = (ctx["instance"].get("engine_state") or {}).get("session_ref")
        m = re.match(r"(?:Unit|Redo) (p\d+)|The author is discussing (p\d+)", message)
        label = (m.group(1) or m.group(2)) if m else ""
        kind = message.split(" ", 1)[0]
        with self.lock:
            self.n += 1
            session = ref or f"session-{self.n}"
            if session in self.active:
                self.overlaps.append(session)
            self.active.add(session)
            self.log.append({"label": label, "kind": kind, "ref": ref,
                             "session": session, "turns": ctx["turns"]})
        base.report_progress(requests=1, last="essay")
        gate = self.gates.get(label)
        try:
            if gate is not None and kind == "Unit":
                gate.wait(10)
            redo_gate = self.redo_gates.get(label)
            if redo_gate is not None and kind == "Redo":
                redo_gate.wait(10)
        finally:
            with self.lock:
                self.active.discard(session)
        self.session_ref = session
        usage = {"input": 1, "cached": 0, "output": 1, "dollars": 0.0,
                 "est_subscription": 0.0}
        out = {"usage": usage, "requests": [], "suggested_blurbs": [],
               "text": "", "proposed": "", "reason": ""}
        if kind == "The":
            if label in self.revise:
                # A change request: the reply carries a revised form.
                return {**out, "text": f"I have revised the proposal for {label}.",
                        "reason": f"copyedit: {label} as asked",
                        "proposed": f"Paragraph {label[1:]} revised."}
            return {**out, "text": f"about {label}: fine as it is",
                    "reason": self.talk_reasons.get(label, "")}
        n = label[1:]
        word = "redone" if kind == "Redo" else "drafted"
        return {**out, "proposed": f"Paragraph {n} {word}.",
                "reason": self.reasons.get(label, f"copyedit: {label} tightened")}

    def sends(self, label: str, kind: str = "Unit") -> list[dict]:
        return [e for e in self.log if e["label"] == label and e["kind"] == kind]


ENGINE = SessionEngine()


def use_engine() -> None:
    contract.register_engine("claude-headless", lambda model: ENGINE)


def page(ws: str, method: str, **params):
    """A call as the page's server makes it: model turns as jobs, the next
    unit drafted ahead."""
    return workflow_page.dispatch(method, {"manuscript": "MS", **params},
                                  workspace=ws, background=True, ahead=True)


def all_jobs(ws: str, iid: str) -> list[dict]:
    return jobs.jobs(api.open_db(ws), iid)


def settle(ws: str, iid: str) -> None:
    """Wait for every job of this process on the instance to end (each
    may start the next draft, so look again until none runs)."""
    for _ in range(10):
        live = [j for j in all_jobs(ws, iid) if j["state"] == "running"]
        if not live:
            return
        for j in live:
            jobs.wait(j["id"], 10)


def units(v: dict) -> dict:
    return {u["label"]: u for u in v["walk"]["units"]}


def fresh_world():
    tl.reset_road()
    use_engine()
    ENGINE.__init__()
    return world()


def test_draft_ahead_becomes_the_next_form() -> None:
    with fresh_world() as (ws, _root):
        iid = to_filters(ws)
        page(ws, "propose", id=iid)
        settle(ws, iid)
        v = call(ws, "instance", id=iid)
        u = units(v)
        check("p1's form arrives and p2 is drafted ahead",
              u["p1"]["state"] == "pending" and len(ENGINE.sends("p2")) == 1
              and v["ahead"] == {**v["ahead"], "label": "p2", "after": "p1",
                                 "state": "ready"}, v["ahead"])
        check("one unit ahead only: nothing drafted for p3",
              not ENGINE.sends("p3"))
        check("the draft is not a form while p1 waits: one unit pending",
              u["p2"]["state"] == "open"
              and [x for x in u if u[x]["state"] == "pending"] == ["p1"], u["p2"])
        main = state(ws, iid).get("session_ref")
        p1, p2 = ENGINE.sends("p1")[0], ENGINE.sends("p2")[0]
        check("the draft ran in a session of its own, built from the record",
              p2["ref"] is None and p2["session"] != p1["session"]
              and main == p1["session"]
              and any(t["unit_label"] == "p1" for t in p2["turns"]), p2)
        check("no job card for the draft", v["job"] is None
              and v["failed_attempts"] == [])

        v = page(ws, "act", id=iid, label="p1", action="accept")
        u = units(v)
        check("p1 ruled, p2's draft is its form at once, not asked again",
              u["p2"]["state"] == "pending"
              and u["p2"]["form"]["proposed"] == "Paragraph 2 drafted."
              and u["p2"]["form"]["reason"] == "copyedit: p2 tightened"
              and len(ENGINE.sends("p2")) == 1, u["p2"])
        check("the draft is adopted, and p3 is drafted ahead in turn",
              [j["state"] for j in all_jobs(ws, iid) if j["method"] == "ahead"][0]
              == "adopted" and v["ahead"]["label"] == "p3", v["ahead"])
        check("the adopted turn leaves the instance's session ref alone",
              state(ws, iid).get("session_ref") == main)
        settle(ws, iid)
        page(ws, "discuss", id=iid, label="p2", text="Is this right?")
        settle(ws, iid)
        talk = ENGINE.sends("p2", "The")[-1]
        check("the instance's next turn resumes its own session and reads "
              "the adopted turn",
              talk["ref"] == main
              and any(t["unit_label"] == "p2" and t["action"] == "start"
                      for t in talk["turns"]), talk["ref"])
        check("no session was ever in two turns at once", not ENGINE.overlaps,
              ENGINE.overlaps)


def test_construction_drafts_ahead() -> None:
    """In construction the next paragraph is drafted ahead too, and a
    ruling makes it the form at once, with no call to work it."""
    with fresh_world() as (ws, _root):
        iid = call(ws, "start", essay="one", kind="refine")["id"]
        call(ws, "brief", id=iid, brief="Keep it plain for a listener.")
        call(ws, "skip", id=iid, reason="No letter this time.", to="construction")
        page(ws, "propose", id=iid)
        settle(ws, iid)
        v = call(ws, "instance", id=iid)
        u = units(v)
        check("construction: p1's form arrives and p2 is drafted ahead",
              u["p1"]["state"] == "pending" and u["p2"]["state"] == "open"
              and (v["ahead"] or {}).get("label") == "p2"
              and v["ahead"]["state"] == "ready", v["ahead"])
        v = page(ws, "act", id=iid, label="p1", action="accept")
        u = units(v)
        check("construction: p1 ruled, p2 is pending at once",
              u["p2"]["state"] == "pending" and u["p2"].get("form"), u["p2"])
        check("construction: the draft is adopted",
              [j["state"] for j in all_jobs(ws, iid) if j["method"] == "ahead"][0]
              == "adopted")


def test_split_unit_drafts_ahead() -> None:
    """A paragraph whose proposal splits into several changes drafts the
    next paragraph ahead while its changes are ruled."""
    from test_workflow_changes import change
    with fresh_world() as (ws, _root):
        iid = call(ws, "start", essay="one", kind="refine")["id"]
        call(ws, "skip", id=iid, reason="No letter this time.", to="construction")
        FAKE.queue.append({"changes": [change("replace", original="first", text="1st"),
                                       change("insert", where="end", text="A close.")],
                           "reason": "copyedit: two changes"})
        page(ws, "propose", id=iid)
        settle(ws, iid)
        v = call(ws, "instance", id=iid)
        u = units(v)
        check("split: p1's changes wait and p2 is drafted ahead",
              u["p1"]["state"] == "split" and u["p1:c1"]["state"] == "pending"
              and (v["ahead"] or {}).get("label") == "p2"
              and v["ahead"]["after"] == "p1", (u["p1"]["state"], v["ahead"]))
        page(ws, "act", id=iid, label="p1:c1", action="accept")
        v = page(ws, "act", id=iid, label="p1:c2", action="reject")
        check("split: the last change ruled, p2 is pending at once",
              units(v)["p2"]["state"] == "pending", units(v)["p2"])


def test_still_drafting_when_ruled() -> None:
    with fresh_world() as (ws, _root):
        iid = to_filters(ws)
        gate = ENGINE.gates["p2"] = threading.Event()
        try:
            page(ws, "propose", id=iid)
            jobs.wait(next(j for j in all_jobs(ws, iid) if j["method"] == "propose")["id"], 10)
            v = call(ws, "instance", id=iid)
            check("the draft is still being drafted while p1 waits",
                  v["ahead"]["state"] == "drafting" and v["job"] is None, v["ahead"])
            out = cli(ws, "walk", iid)
            check("walk says so", "drafted ahead: p2 drafting" in out, out)
            v = page(ws, "act", id=iid, label="p1", action="accept")
            check("the author rules p1 while it drafts; p2 is not yet a form",
                  units(v)["p2"]["state"] == "open" and units(v)["p1"]["state"] == "accepted")
            v = page(ws, "propose", id=iid)
            check("asking for the next unit shows the job working on p2",
                  v["job"]["state"] == "running" and v["job"]["method"] == "propose"
                  and v["walk"]["next"] == "p2", v["job"])
        finally:
            gate.set()
        settle(ws, iid)
        v = call(ws, "instance", id=iid)
        check("propose waited for the draft: it is p2's form, sent once",
              units(v)["p2"]["state"] == "pending"
              and units(v)["p2"]["form"]["proposed"] == "Paragraph 2 drafted."
              and len(ENGINE.sends("p2")) == 1, units(v)["p2"])
        check("the job ends with nothing failed",
              v["job"] is None and not v["failed_attempts"])


def test_cli_propose_waits_and_never_doubles() -> None:
    with fresh_world() as (ws, _root):
        iid = to_filters(ws)
        gate = ENGINE.gates["p2"] = threading.Event()
        try:
            page(ws, "propose", id=iid)
            jobs.wait(next(j for j in all_jobs(ws, iid) if j["method"] == "propose")["id"], 10)
            cli(ws, "unit", iid, "p1", "--accept")
            threading.Timer(0.5, gate.set).start()
            out = cli(ws, "propose", iid, "--wait")
        finally:
            gate.set()
        settle(ws, iid)
        v = call(ws, "instance", id=iid)
        check("the CLI's propose waits for the page's draft and adopts it",
              units(v)["p2"]["state"] == "pending" and len(ENGINE.sends("p2")) == 1
              and "Paragraph 2 drafted." in out, out[-400:])
        check("the CLI drafts nothing ahead itself", not ENGINE.sends("p3"))
        cli_exit(ws, "propose", iid, "--wait")
        check("and a second propose is refused while p2 waits, not sent",
              len(ENGINE.sends("p2")) == 1)


def _ahead_state(ws: str, iid: str) -> list[tuple[str, str]]:
    return [(j["params"]["label"], j["state"]) for j in all_jobs(ws, iid)
            if j["method"] == "ahead"]


def test_discarded_on_redo_discussion_principle() -> None:
    with fresh_world() as (ws, _root):
        iid = to_filters(ws)
        page(ws, "propose", id=iid)
        settle(ws, iid)
        page(ws, "discuss", id=iid, label="p1", text="Why this change?")
        settle(ws, iid)
        check("a plain question about p1 keeps the draft of p2",
              _ahead_state(ws, iid) == [("p2", "done")]
              and call(ws, "instance", id=iid)["ahead"]["label"] == "p2"
              and len(ENGINE.sends("p2")) == 1, _ahead_state(ws, iid))
        ENGINE.talk_reasons["p1"] = "a principle: no semicolons in this essay"
        page(ws, "discuss", id=iid, label="p1", text="No semicolons, ever.")
        settle(ws, iid)
        check("a discussion that flags a principle discards it, and none is "
              "made while p1 is unsettled",
              _ahead_state(ws, iid) == [("p2", "discarded")]
              and call(ws, "instance", id=iid)["ahead"] is None, _ahead_state(ws, iid))
        why = next(j for j in all_jobs(ws, iid) if j["method"] == "ahead")["error"]
        check("the discarded draft says why",
              "discuss on p1 flagged a principle" in why, why)
        page(ws, "act", id=iid, label="p1", action="redo", blurbs=["too much"])
        settle(ws, iid)
        check("p1's redo settles it: p2 is drafted again after it",
              _ahead_state(ws, iid) == [("p2", "discarded"), ("p2", "done")]
              and len(ENGINE.sends("p2")) == 2, _ahead_state(ws, iid))
        ENGINE.revise.add("p1")
        page(ws, "discuss", id=iid, label="p1", text="Make it plainer.")
        settle(ws, iid)
        v = call(ws, "instance", id=iid)
        why = [j for j in all_jobs(ws, iid) if j["method"] == "ahead"][1]["error"]
        check("a discussion that revises p1's form discards the draft, and "
              "p2 is drafted again on the new form",
              [s for _l, s in _ahead_state(ws, iid)] == ["discarded", "discarded", "done"]
              and "discuss on p1 revised its form" in why
              and units(v)["p1"]["form"]["proposed"] == "Paragraph 1 revised.",
              (_ahead_state(ws, iid), why))
        ENGINE.revise.discard("p1")
        page(ws, "act", id=iid, label="p1", action="restore")
        settle(ws, iid)
        check("back to the previous proposal keeps the draft",
              [s for _l, s in _ahead_state(ws, iid)] == ["discarded", "discarded", "done"]
              and units(call(ws, "instance", id=iid))["p1"]["form"]["proposed"]
              == "Paragraph 1 redone.")
        page(ws, "act", id=iid, label="p1", action="redo", blurbs=["still"])
        settle(ws, iid)
        check("a redo discards the draft and drafts it again on the new form",
              [s for _l, s in _ahead_state(ws, iid)]
              == ["discarded", "discarded", "discarded", "done"])
        page(ws, "principle", id=iid, words="never a semicolon")
        settle(ws, iid)
        check("a principle recorded discards the draft; none until p1 settles",
              [s for _l, s in _ahead_state(ws, iid)][-1] == "discarded"
              and call(ws, "instance", id=iid)["ahead"] is None)
        v = page(ws, "act", id=iid, label="p1", action="accept")
        check("p1 ruled with no draft: p2 waits to be proposed",
              units(v)["p2"]["state"] == "open" and v["ahead"] is None)
        sent = len(ENGINE.sends("p2"))
        page(ws, "propose", id=iid)
        settle(ws, iid)
        v = call(ws, "instance", id=iid)
        check("and is proposed afresh, on the instance's session",
              units(v)["p2"]["state"] == "pending"
              and len(ENGINE.sends("p2")) == sent + 1
              and ENGINE.sends("p2")[-1]["ref"] == state(ws, iid)["session_ref"])

        # A draft made stale behind the walk's back is discarded at adoption.
        db = api.open_db(ws)
        settle(ws, iid)
        check("p3 is drafted ahead of p2", _ahead_state(ws, iid)[-1] == ("p3", "done"))
        db.update("workflow_instances", iid,
                  {"filters": '["copyedit"]'})
        page(ws, "act", id=iid, label="p2", action="accept")
        check("a draft made on other filters is discarded, never adopted",
              _ahead_state(ws, iid)[-1] == ("p3", "discarded")
              and units(call(ws, "instance", id=iid))["p3"]["state"] == "open")
        check("no session was ever in two turns at once", not ENGINE.overlaps)


def _split_p1(ws: str) -> str:
    """Construction with p1's proposal split into three changes, p2
    drafted ahead."""
    from test_workflow_changes import change
    iid = call(ws, "start", essay="one", kind="refine")["id"]
    call(ws, "skip", id=iid, reason="No letter this time.", to="construction")
    FAKE.queue.append({"changes": [change("replace", original="first", text="1st"),
                                   change("insert", where="end", text="A close."),
                                   change("insert", where="start", text="An opening.")],
                       "reason": "copyedit: three changes"})
    page(ws, "propose", id=iid)
    settle(ws, iid)
    check("split: p1's changes wait and p2 is drafted ahead",
          _ahead_state(ws, iid) == [("p2", "done")], _ahead_state(ws, iid))
    return iid


def _discuss(ws: str, iid: str, label: str, reply: dict) -> dict:
    FAKE.queue.append(reply)
    page(ws, "discuss", id=iid, label=label, text="About this change.")
    settle(ws, iid)
    return call(ws, "instance", id=iid)


REVISED = {"text": "I have revised the proposal.", "reason": "copyedit: his word",
           "changes": [{"kind": "insert", "original": "", "where": "end",
                        "quote": "", "text": "A better close."}]}


def test_revised_by_discussion_drafts_the_next() -> None:
    """A discussion that revises the form waiting settles it as its next
    form would (owner: "in the normal case when I don't have any feedback
    on P2 or I accept P2 or I edit and accept P2, that means that you
    should be able to work on P3 without me having to say work on P3"):
    the draft made on the old form is dropped and the next unit is
    drafted on the new one, for one form and for one change of a split
    unit alike."""
    with fresh_world() as (ws, _root):
        iid = call(ws, "start", essay="one", kind="refine")["id"]
        call(ws, "skip", id=iid, reason="No letter this time.", to="construction")
        page(ws, "propose", id=iid)
        settle(ws, iid)
        v = _discuss(ws, iid, "p1", {**REVISED, "changes": [], "proposed": "A new p1."})
        check("one unit revised by a discussion: p2 is drafted again on it",
              _ahead_state(ws, iid) == [("p2", "discarded"), ("p2", "done")]
              and units(v)["p1"]["form"]["proposed"] == "A new p1."
              and v["ahead"]["label"] == "p2", _ahead_state(ws, iid))

    with fresh_world() as (ws, _root):
        iid = _split_p1(ws)
        v = _discuss(ws, iid, "p1:c2", REVISED)
        check("a change of a split unit revised by a discussion: p2 is "
              "drafted again on the new form",
              _ahead_state(ws, iid) == [("p2", "discarded"), ("p2", "done")]
              and units(v)["p1:c2"]["form"]["changes"][0]["text"] == "A better close."
              and v["ahead"]["label"] == "p2", (_ahead_state(ws, iid), units(v)["p1:c2"]))
        for lab in ("p1:c1", "p1:c2"):
            page(ws, "act", id=iid, label=lab, action="accept")
        v = page(ws, "act", id=iid, label="p1:c3", action="reject")
        check("the last change ruled, p2 is pending at once",
              units(v)["p2"]["state"] == "pending"
              and _ahead_state(ws, iid)[1] == ("p2", "adopted"), _ahead_state(ws, iid))


def test_discussion_of_a_change_that_does_not_revise() -> None:
    """A discussion of one change that flags a principle drops the draft
    and drafts nothing while the unit is unsettled; a plain question that
    revises nothing keeps the draft and drafts nothing again."""
    with fresh_world() as (ws, _root):
        iid = _split_p1(ws)
        _discuss(ws, iid, "p1:c2", {"text": "Fine as it is.", "reason": ""})
        check("a plain question on a change keeps the draft, drafted once",
              _ahead_state(ws, iid) == [("p2", "done")], _ahead_state(ws, iid))
        v = _discuss(ws, iid, "p1:c2", {"text": "Noted.",
                                        "reason": "a principle: no semicolons"})
        check("a discussion of a change that flags a principle drops the "
              "draft and drafts nothing",
              _ahead_state(ws, iid) == [("p2", "discarded")] and v["ahead"] is None,
              _ahead_state(ws, iid))
        v = _discuss(ws, iid, "p1:c3", {"text": "Fine as it is.", "reason": ""})
        check("a later plain question does not draft it either",
              _ahead_state(ws, iid) == [("p2", "discarded")] and v["ahead"] is None,
              _ahead_state(ws, iid))


def test_principle_flag_drafts_nothing() -> None:
    with fresh_world() as (ws, _root):
        iid = to_filters(ws)
        ENGINE.reasons["p1"] = ("copyedit: p1 tightened. I take your plainness "
                                "as a principle for this essay.")
        page(ws, "propose", id=iid)
        settle(ws, iid)
        check("a reason that flags a principle (Q24) drafts nothing ahead",
              not _ahead_state(ws, iid) and not ENGINE.sends("p2"))


def test_no_concurrent_use_of_one_session() -> None:
    with fresh_world() as (ws, _root):
        iid = to_filters(ws)
        gate = ENGINE.gates["p2"] = threading.Event()
        redo_gate = ENGINE.redo_gates["p1"] = threading.Event()
        try:
            page(ws, "propose", id=iid)
            jobs.wait(next(j for j in all_jobs(ws, iid) if j["method"] == "propose")["id"], 10)
            v = page(ws, "act", id=iid, label="p1", action="redo", blurbs=["shorter"])
            check("the author's redo of p1 is not held by the draft",
                  (v["job"] or {}).get("method") == "act", v["job"])
            redo_gate.set()
            jobs.wait(v["job"]["id"], 10)
            redo = ENGINE.sends("p1", "Redo")[-1]
            draft = ENGINE.sends("p2")[0]
            check("while the draft runs, the redo runs on the instance's "
                  "session and the draft on its own",
                  redo["ref"] == ENGINE.sends("p1")[0]["session"]
                  and draft["ref"] is None and redo["session"] != draft["session"])
        finally:
            redo_gate.set()
            gate.set()
        settle(ws, iid)
        check("no session was in two turns at once", not ENGINE.overlaps,
              ENGINE.overlaps)
        check("the instance's session ref is the redo's, never the draft's",
              state(ws, iid)["session_ref"] == ENGINE.sends("p1", "Redo")[-1]["session"])
        check("the draft that was running when p1 was redone is dropped",
              _ahead_state(ws, iid)[0] == ("p2", "discarded"))


def test_page_shows_it() -> None:
    wf = (ROOT / "web/audiobook/src/Workflows.tsx").read_text()
    server = (ROOT / "authorlm/audiobook_server.py").read_text()
    check("the view type carries the draft ahead",
          'ahead?: { label: string; after: string; state: "drafting" | "ready"' in wf)
    check("the progress line says the next unit is drafted or drafting",
          "is drafted and shows as soon as you rule." in wf
          and "is being drafted meanwhile." in wf
          and "Working {w.next" in wf)
    check("the page looks again while it drafts",
          'const drafting = !jobRunning && view?.ahead?.state === "drafting";' in wf)
    check("the page's server asks for drafts ahead",
          "background=True,\n" in server and "ahead=True)" in server)


def main() -> None:
    saved = contract._FACTORIES.get("claude-headless")
    try:
        tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
        for t in tests:
            print(t.__name__)
            t()
    finally:
        if saved is not None:
            contract.register_engine("claude-headless", saved)
    print(f"{PASSED} checks passed")


if __name__ == "__main__":
    main()
