"""Unit pins for workflow_page's working-text walk helpers.

`test_workflow_changes` and `test_workflow_filters_fast` cover walks through
the page. These pin `_apply_unit` and `_walk_over`: accepted changes land
in order; a missing original is not applied and is named; construction
splits several changes into child forms; a filter merge of an edited unit
replaces the whole unit (never one change's span) — wrong answers here
double a heading on land or leave a cut standing (#548 change kinds,
#569 whole-section edit).
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

os.environ["AUTHORLM_CONFIG"] = "/nonexistent/authorlm-test/config.toml"
os.environ["AUTHORLM_ENV"] = "/nonexistent/authorlm-test/.env"
os.environ["AUTHORLM_CLIENT"] = "none"

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from authorlm import workflow_page as wp  # noqa: E402

PASSED = 0


def check(label: str, cond: bool, detail: object = "") -> None:
    global PASSED
    print(f"  [{'ok' if cond else 'FAIL'}] {label}"
          + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        raise AssertionError(label)
    PASSED += 1


def change(kind: str, original: str = "", text: str = "",
           where: str = "", quote: str = "") -> dict:
    return {"kind": kind, "original": original, "where": where,
            "quote": quote, "text": text}


def test_apply_unit() -> None:
    u = {"state": "pending", "applied": [
        change("replace", "old", "new")], "before": "old"}
    check("non-CHANGED states leave the text alone",
          wp._apply_unit("old bit", u) == "old bit" and "pairs" not in u)

    accepted = {"state": "accepted", "before": "Say old words.",
                "applied": [change("replace", "old", "new")]}
    out = wp._apply_unit("Say old words.", accepted)
    check("an accepted replace lands and records pairs",
          out == "Say new words." and accepted.get("pairs"), (out, accepted))

    edited = {"state": "edited", "before": "gone",
              "applied": [change("cut", "gone")]}
    out = wp._apply_unit("Prefix. gone Suffix.", edited, cursor=0)
    check("an edited cut removes its original",
          "gone" not in out and "Prefix." in out and "Suffix." in out, out)

    miss = {"state": "accepted", "before": "unit",
            "applied": [change("replace", "not here", "x")]}
    before = "unit stays"
    out = wp._apply_unit(before, miss)
    check("a missing original is not applied and names why",
          out == before and "unapplied" in miss and miss["unapplied"], miss)


def test_walk_over_split_and_merge() -> None:
    text = "Alpha one.\n\nBeta two.\n\nGamma three."
    # Construction: several changes on p1 split into child forms.
    hist = {
        "p1": [{
            "seq": 1, "action": "propose", "engine": "claude", "model": "m",
            "reason": "two fixes", "proposed": "", "reply": "",
            "author_text": "", "edits": {"changes": [
                change("replace", "Alpha", "Alfa"),
                change("replace", "one", "1"),
            ]},
        }],
    }
    walk = wp._walk_over(text, "paragraph", "walk", hist, merge=False)
    p1 = next(u for u in walk["units"] if u["label"] == "p1")
    kids = [u for u in walk["units"] if u.get("parent") == "p1"]
    check("several construction changes split into child forms",
          p1["state"] == "split" and len(kids) == 2
          and kids[0]["label"] == "p1:c1" and kids[1]["label"] == "p1:c2",
          (p1, [k["label"] for k in kids]))
    check("split children stay pending until ruled; text is unchanged",
          all(k["state"] == "pending" for k in kids)
          and walk["text"] == text, walk["text"])

    # Filters merge: an edited unit replaces the whole section, not one span.
    section = "## A\n\nIn A.\n\n## B\n\nIn B."
    mine = "## A\n\nMy own A, rewritten.\n\n"
    filt = {
        "s1": [
            {"seq": 1, "action": "propose", "engine": "claude", "model": "m",
             "reason": "copyedit: a fix", "proposed": "", "reply": "",
             "author_text": "", "edits": {"changes": [
                 change("replace", "In A.", "In A!")]}},
            {"seq": 2, "action": "edit", "engine": "", "model": "",
             "reason": "", "proposed": "", "reply": "",
             "author_text": mine.strip("\n"),
             "edits": {"changes": []}},
        ],
    }
    walk = wp._walk_over(section, "section", "walk", filt, merge=True)
    s1 = next(u for u in walk["units"] if u["label"] == "s1")
    check("a filter edit is whole-unit replace of the author's text",
          s1["state"] == "edited"
          and s1["applied"] == [change("replace", text=mine.strip("\n"))]
          and s1.get("merged") is True, s1)
    check("the working text holds the author's section once",
          walk["text"].count("## A") == 1
          and "My own A, rewritten." in walk["text"]
          and "In A." not in walk["text"]
          and "## B" in walk["text"], walk["text"])

    # A later open paragraph whose text an earlier accepted cut removed.
    cut_hist = {
        "p1": [{
            "seq": 1, "action": "propose", "engine": "claude", "model": "m",
            "reason": "drop the next", "proposed": "", "reply": "",
            "author_text": "", "edits": {"changes": [
                change("cut", "Beta two.")]}},
            {"seq": 2, "action": "accept", "engine": "", "model": "",
             "reason": "", "proposed": "", "reply": "",
             "author_text": "", "edits": {"changes": [
                 change("cut", "Beta two.")]}},
        ],
    }
    walk = wp._walk_over(text, "paragraph", "walk", cut_hist, merge=False)
    labels = {u["label"]: u["state"] for u in walk["units"]}
    check("a later open paragraph whose text was cut is gone",
          labels.get("p1") == "accepted" and labels.get("p2") == "gone"
          and "Beta two." not in walk["text"]
          and "Gamma three." in walk["text"], (labels, walk["text"]))


def main() -> None:
    for name, fn in sorted((k, v) for k, v in globals().items()
                           if k.startswith("test_")):
        print(name)
        fn()
    print(f"{PASSED} checks passed")


if __name__ == "__main__":
    main()
