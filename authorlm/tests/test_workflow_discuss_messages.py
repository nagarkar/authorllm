"""Unit pins for discuss/edit/redo message doors and revisability.

`test_workflow_page` and open #577 cover the discuss verbs and the
revises/unsettles/`_is_form` doors. These pin the pure helpers that
decide whether a unit may take a revised form, which form shape the
engine must return at each step/label, and the exact instructions in
discuss / Edit… / redo messages — a wrong shape or gate leaves the
engine rewriting a filter unit whole (#561), revising a ruled unit
without reopen (#565), or dropping bracket tags from an Edit… (#568).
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


def test_revisable() -> None:
    for state in ("pending", "passed"):
        check(f"{state} may be revised on any step",
              wp._revisable("filters", {"state": state}) is True)
    check("a wrap-up item that is still open may get a first proposal",
          wp._revisable("wrapup", {"state": "open"}) is True)
    check("open outside wrap-up is not revisable",
          wp._revisable("construction", {"state": "open"}) is False)
    check("a ruled unit must be reopened first",
          wp._revisable("filters", {"state": "accepted"}) is False
          and wp._revisable("wrapup", {"state": "edited"}) is False)


def test_form_shape() -> None:
    check("filters ask for changes only, never the unit rewritten",
          wp._form_shape("filters", "p1") is wp.FILTER_CHANGES_HOW
          or wp._form_shape("filters", "p1") == wp.FILTER_CHANGES_HOW)
    check("a wrap-up item asks for proposed text",
          "`proposed`" in wp._form_shape("wrapup", "w1")
          and "takes the item's place" in wp._form_shape("wrapup", "w1"))
    check("a beat plan asks for placement",
          "placement" in wp._form_shape("construction", "b1:plan"))
    check("a beat's insert or paragraph asks for revised text in proposed",
          "revised text" in wp._form_shape("construction", "b1:insert")
          and "revised text" in wp._form_shape("construction", "b2:p3"))
    check("an ordinary construction unit keeps CHANGES_HOW",
          wp._form_shape("construction", "p1") is wp.CHANGES_HOW
          or wp._form_shape("construction", "p1") == wp.CHANGES_HOW)


def test_discuss_message() -> None:
    pending = {"state": "pending", "form": {
        "reason": "tighten the opening", "proposed": "Shorter."}}
    msg = wp._discuss_message("p1", pending, "Make it shorter.",
                              step="filters", revisable=True)
    check("a waiting revisable discuss names the proposal and asks for a change",
          "proposal waiting" in msg and "Shorter." in msg
          and "Make it shorter." in msg
          and "I have revised the proposal" in msg
          and "Return only what changes" in msg, msg[:400])

    passed = {"state": "passed", "text": "As it stands.", "form": {}}
    msg = wp._discuss_message("b1:plan", passed, "Where does this go?",
                              step="construction", revisable=True)
    check("a passed revisable unit still invites a revised plan shape",
          "its plan" in msg and "Where does this go?" in msg
          and "placement" in msg
          and "propose nothing" in msg, msg[:500])

    ruled = {"state": "accepted", "text": "Landed words.", "form": {}}
    msg = wp._discuss_message("p2", ruled, "Why this cut?",
                              step="construction", revisable=False)
    check("a non-revisable discuss is words only: no new proposal",
          "not waiting for a ruling" in msg
          and "leave `proposed` and `changes` empty" in msg
          and "Why this cut?" in msg
          and "Landed words." in msg, msg[:400])


def test_edit_and_filters_message() -> None:
    msg = wp._edit_message("p1", "Lead [Footnote: a note] and [Suggestion: fix].")
    check("Edit… names every supported tag and keeps the author's text",
          all(f"[{t}: ...]" in msg for t in wp.SUPPORTED_TAGS)
          and "Lead [Footnote: a note]" in msg
          and msg.startswith("The author edited p1"), msg)

    base = "Propose the next unit."
    check("filters append the changes-only how",
          wp.FILTER_CHANGES_HOW.strip() in wp._filters_message("filters", base)
          and wp._filters_message("construction", base) == base)


def test_thread_and_redo_message() -> None:
    thread = wp._thread_text([
        {"author": "cut the aside", "reply": "kept for tone"},
        {"author": "then cut it", "reply": "done"},
    ])
    check("discussion turns pair author then reply",
          thread == ("The author: cut the aside\nYou: kept for tone\n\n"
                     "The author: then cut it\nYou: done"), thread)

    redo = wp._redo_message("p1", ["too long", "passive"], "Prefer active.",
                            discussion=[{"author": "shorter", "reply": "ok"}],
                            filters=True)
    check("a filter redo carries blurbs, free text, the thread, and changes-only",
          redo.startswith("Redo p1.")
          and "too long; passive" in redo
          and "Prefer active." in redo
          and "The author: shorter" in redo
          and wp.FILTER_CHANGES_HOW.strip() in redo, redo[:500])
    check("without filters flag, CHANGES_HOW is not forced on",
          wp.FILTER_CHANGES_HOW.strip()
          not in wp._redo_message("p1", [], ""))


def main() -> None:
    for name, fn in sorted((k, v) for k, v in globals().items()
                           if k.startswith("test_")):
        print(name)
        fn()
    print(f"{PASSED} checks passed")


if __name__ == "__main__":
    main()
