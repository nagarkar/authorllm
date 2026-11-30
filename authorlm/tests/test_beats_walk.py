"""Unit pins for workflow_page._beats_walk: beat-by-beat construction.

`test_workflow_changes` covers the page verbs (plan → insert → leftover →
cover → conclude). These pin the pure walk: empty hist asks for the first
plan; an accepted insert leaves old paragraphs standing and opens leftovers
only for what the plan supersedes; a missing anchor falls back to the
previous beat (else start); coverage and conclude gate the end. Drift here
replaces the old essay, drops leftovers, or leaves a move/insert at the
wrong place (#547).
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

os.environ["AUTHORLM_CONFIG"] = "/nonexistent/authorlm-test/config.toml"
os.environ["AUTHORLM_ENV"] = "/nonexistent/authorllm-test/.env"
os.environ["AUTHORLM_CLIENT"] = "none"

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from authorlm import workflow_page as wp  # noqa: E402

PASSED = 0
ESSAY = "# One\n\nThe first.\n\nThe second.\n\nThe third.\n"


def check(label: str, cond: bool, detail: object = "") -> None:
    global PASSED
    print(f"  [{'ok' if cond else 'FAIL'}] {label}"
          + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        raise AssertionError(label)
    PASSED += 1


def form_turn(seq: int, proposed: str = "", placement=None) -> dict:
    return {
        "seq": seq, "action": "propose", "engine": "claude", "model": "m",
        "reason": "r", "proposed": proposed, "reply": "ok",
        "author_text": "", "edits": {
            "placement": placement, "changes": [],
        },
    }


def accept(seq: int, text: str = "") -> dict:
    return {"seq": seq, "action": "accept", "engine": "", "model": "",
            "reason": "", "proposed": "", "reply": "", "author_text": text,
            "edits": {}}


def test_empty_asks_first_plan() -> None:
    got = wp._beats_walk(ESSAY, "section", {})
    check("empty hist asks for b1:plan and leaves the essay alone",
          got["next"] == "b1:plan"
          and got["units"] == []
          and got["text"] == ESSAY
          and got["unclaimed"] == [1, 2, 3]
          and not got["concluded"] and not got["end"], got)


def test_insert_leaves_old_text_and_opens_leftover() -> None:
    placement = {"where": "start", "quote": "", "supersedes": ["The second"]}
    hist = {
        "b1:plan": [form_turn(1, proposed="plan", placement=placement),
                    accept(2)],
        "b1:insert": [form_turn(3, proposed="A new opening."),
                      accept(4, text="A new opening.")],
    }
    got = wp._beats_walk(ESSAY, "section", hist)
    check("accepted insert is at the start and every old paragraph stays",
          got["text"] == ("# One\n\nA new opening.\n\nThe first.\n\n"
                          "The second.\n\nThe third.\n"), got["text"])
    units = {u["label"]: u for u in got["units"]}
    check("only the superseded paragraph is a leftover cut",
          "b1:x2" in units and units["b1:x2"]["state"] == "pending"
          and units["b1:x2"]["before"] == "The second."
          and units["b1:x2"]["form"]["changes"][0]["kind"] == "cut"
          and "b1:x1" not in units and "b1:x3" not in units, units.keys())
    check("unclaimed are the paragraphs no beat named",
          got["unclaimed"] == [1, 3] and got["next"] == "b1:x2",
          {"unclaimed": got["unclaimed"], "next": got["next"]})


def test_fallen_anchor_falls_back_to_previous_beat() -> None:
    hist = {
        "b1:plan": [form_turn(1, placement={"where": "start", "quote": "",
                                            "supersedes": []}), accept(2)],
        "b1:insert": [form_turn(3, proposed="NEW1"),
                      accept(4, text="NEW1")],
        "b1:done": [accept(5)],
        "b2:plan": [form_turn(6, placement={
            "where": "after", "quote": "GONE PARAGRAPH", "supersedes": []}),
                    accept(7)],
        "b2:insert": [form_turn(8, proposed="NEW2"),
                      accept(9, text="NEW2")],
    }
    got = wp._beats_walk(ESSAY, "section", hist)
    ins = next(u for u in got["units"] if u["label"] == "b2:insert")
    check("a missing anchor falls back after the previous beat's text",
          ins["anchor"] == {"where": "after", "quote": "NEW1"}
          and got["text"].index("NEW1") < got["text"].index("NEW2"),
          {"anchor": ins.get("anchor"), "text": got["text"]})


def test_cover_and_conclude() -> None:
    placement = {"where": "start", "quote": "", "supersedes": ["The second"]}
    base = {
        "b1:plan": [form_turn(1, proposed="plan", placement=placement),
                    accept(2)],
        "b1:insert": [form_turn(3, proposed="NEW"), accept(4, text="NEW")],
        "b1:x2": [accept(5)],  # leftover cut accepted
        "beats:cover": [form_turn(6)],  # cover asked
    }
    got = wp._beats_walk(ESSAY, "section", base)
    cover = [u["label"] for u in got["units"] if u.get("kind") == "cover"]
    check("once cover is asked, unclaimed paragraphs become cover forms",
          got["cover_asked"] is True
          and cover == ["beats:cover:p1", "beats:cover:p3"], cover)

    # Keep is recorded as reject (act("keep") → reject); cut as an author edit.
    ruled = dict(base)
    ruled["beats:cover:p1"] = [{
        "seq": 7, "action": "reject", "engine": "", "model": "",
        "reason": "", "proposed": "", "reply": "", "author_text": "",
        "edits": {},
    }]
    ruled["beats:cover:p3"] = [{
        "seq": 8, "action": "edit", "engine": "", "model": "",
        "reason": "", "proposed": "", "reply": "",
        "author_text": "(cut: the author takes this out)",
        "edits": {"changes": [{"kind": "cut", "original": "", "where": "",
                               "quote": "", "text": ""}]},
    }]
    ruled["beats:end"] = [accept(9)]
    got = wp._beats_walk(ESSAY, "section", ruled)
    check("concluded with no pending units ends the walk",
          got["concluded"] is True
          and got["end"] is True
          and all(u["state"] != "pending" for u in got["units"]),
          [(u["label"], u["state"]) for u in got["units"]])
    check("keep leaves the paragraph; cut takes the other unclaimed out",
          "The first." in got["text"] and "The third." not in got["text"]
          and "NEW" in got["text"], got["text"])


def main() -> None:
    for name, fn in sorted((k, v) for k, v in globals().items()
                           if k.startswith("test_")):
        print(name)
        fn()
    print(f"{PASSED} checks passed")


if __name__ == "__main__":
    main()
