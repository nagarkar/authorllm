"""Unit pins for discuss/restore doors and filter edit-on-author-text.

`test_workflow_page` and `test_workflow_filters_fast` cover the page verbs.
These pin the pure helpers that decide whether a discussion revised the
form (vs a question), whether that revision unsettles a draft ahead, which
turns count as the form itself, and how an engine reply to a bracketed
edit is composed onto the author's text — wrong answers here leave a
revised form unreachable, clear a waiting draft for a plain question, or
drop the author's edit from the form (#565 discuss, #568 author text).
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


def test_revises_and_unsettles() -> None:
    prev = {"seq": 3, "proposed": "old form", "reason": "tighten"}
    revised = {"action": "discuss", "reason": "please shorten it",
               "edits": {"revises": prev, "changes": [
                   change("replace", text="new form")]}}
    check("a discuss turn that carries revises returns that form",
          wp.revises(revised) == prev)
    check("a discuss without revises is None",
          wp.revises({"action": "discuss", "reason": "why this cut?",
                      "edits": {}}) is None
          and wp.revises({"action": "propose", "edits": {"revises": prev}})
          is None)

    check("a revision unsettles a draft ahead",
          wp.unsettles(revised) is True)
    check("a principle mention in the reason unsettles without a revision",
          wp.unsettles({"action": "discuss", "reason": "new principle: no Qs",
                        "edits": {}}) is True
          and wp.unsettles({"action": "discuss",
                            "reason": "Principles of the walk",
                            "edits": {}}) is True)
    check("a plain question does not unsettle",
          wp.unsettles({"action": "discuss", "reason": "why this cut?",
                        "edits": {}}) is False
          and wp.unsettles({"action": "propose", "reason": "principle X",
                            "edits": {"revises": prev}}) is False)


def test_is_form() -> None:
    check("a model turn sets the form",
          wp._is_form({"engine": "claude", "action": "propose"}) is True)
    check("restore sets the form even with no engine",
          wp._is_form({"engine": "", "action": "restore"}) is True)
    check("author accept / discuss / edit without an engine are not the form",
          wp._is_form({"engine": "", "action": "accept"}) is False
          and wp._is_form({"engine": "", "action": "discuss"}) is False
          and wp._is_form({"engine": "", "action": "edit"}) is False)


def test_on_authors_text() -> None:
    # Engine answered a bracketed edit with changes that fit the author's
    # text: the form becomes that composed text as one whole-unit proposal.
    form = {
        "action": "edit", "engine": "claude", "author_text":
            "My own words here, quite different.",
        "proposed": "", "edits": {"changes": [
            change("replace", "quite different", "very different")]},
    }
    out = wp._on_authors_text(form)
    check("fitting changes become the author's text as the proposed form",
          out["proposed"] == "My own words here, very different."
          and out["edits"]["changes"] == [], out)

    # A change that does not fit leaves the form as it was.
    miss = {
        "action": "edit", "engine": "claude",
        "author_text": "Author rewrite only.",
        "proposed": "engine saw this",
        "edits": {"changes": [change("replace", "not in author", "x")]},
    }
    same = wp._on_authors_text(miss)
    check("a change that misses the author's text leaves the form alone",
          same is miss or (same["proposed"] == "engine saw this"
                           and same["edits"]["changes"]
                           == miss["edits"]["changes"]), same)

    # Non-edit / no engine / no changes / blank author text: leave alone.
    for label, row in (
        ("propose", {"action": "propose", "engine": "claude",
                     "author_text": "x", "edits": {"changes": [
                         change("replace", "x", "y")]}}),
        ("no engine", {"action": "edit", "engine": "",
                       "author_text": "x", "edits": {"changes": [
                           change("replace", "x", "y")]}}),
        ("no changes", {"action": "edit", "engine": "claude",
                        "author_text": "x", "edits": {"changes": []}}),
        ("blank author", {"action": "edit", "engine": "claude",
                          "author_text": "  \n", "edits": {"changes": [
                              change("replace", "a", "b")]}}),
    ):
        check(f"{label} leaves the form untouched",
              wp._on_authors_text(row) is row or wp._on_authors_text(row) == row)


def main() -> None:
    for name, fn in sorted((k, v) for k, v in globals().items()
                           if k.startswith("test_")):
        print(name)
        fn()
    print(f"{PASSED} checks passed")


if __name__ == "__main__":
    main()
