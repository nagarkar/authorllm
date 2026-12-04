"""Unit pins for draft-ahead gate helpers.

`test_workflow_ahead` covers the page verbs that start, keep and adopt a
draft of the next unit. These pin the pure doors that decide whether the
author's call leaves that draft standing (`_keeps_ahead`), which top-level
unit is next (`_next_top`), and how a draft records the walk's unit
(`_ahead_unit`) — wrong answers discard a draft on a plain accept, keep
one through a redo, or adopt a draft after the filters or mode moved
(#583 / #585 / #589).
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


def test_keeps_ahead() -> None:
    for method in ("overview", "propose", "discuss", "job_dismiss", "land"):
        check(f"{method} leaves a draft ahead standing",
              wp._keeps_ahead(method, {}) is True)

    check("ruling a unit (accept) keeps the draft",
          wp._keeps_ahead("act", {"action": "accept"}) is True)
    check("an as-is edit keeps the draft",
          wp._keeps_ahead("act", {"action": "edit", "as_is": True,
                                  "text": "Keep [improve this]"}) is True)
    check("a plain author edit (no bracket) keeps the draft",
          wp._keeps_ahead("act", {"action": "edit",
                                  "text": "My own words."}) is True)

    check("a redo drops the draft (it runs as a model turn)",
          wp._keeps_ahead("act", {"action": "redo"}) is False)
    check("a bracketed edit drops the draft (engine turn)",
          wp._keeps_ahead("act", {"action": "edit",
                                  "text": "Please [tighten this]"}) is False)
    check("changing the unit or mode drops the draft",
          wp._keeps_ahead("unit", {"mode": "beats"}) is False
          and wp._keeps_ahead("filters", {}) is False)


def test_next_top() -> None:
    walk = {"units": [
        {"label": "p1"},
        {"label": "p1:c1", "parent": "p1"},
        {"label": "p1:c2", "parent": "p1"},
        {"label": "p2"},
        {"label": "p3"},
    ]}
    check("the next top-level unit skips child forms of a split",
          wp._next_top(walk, "p1") == {"label": "p2"})
    check("the last top-level unit has no next",
          wp._next_top(walk, "p3") is None)
    check("an unknown label has no next",
          wp._next_top(walk, "gone") is None)
    check("a child label is not a top and yields no next",
          wp._next_top(walk, "p1:c1") is None)


def test_ahead_unit() -> None:
    check("at the filters the draft is keyed by filter_unit",
          wp._ahead_unit({"step": "filters", "filter_unit": "section",
                          "unit": "paragraph",
                          "construction_mode": "beats"}) == "section")
    check("at construction the draft is keyed by unit:mode",
          wp._ahead_unit({"step": "construction", "filter_unit": "section",
                          "unit": "paragraph",
                          "construction_mode": "beats"})
          == "paragraph:beats")
    check("paragraph construction is its own key",
          wp._ahead_unit({"step": "construction", "filter_unit": "section",
                          "unit": "paragraph",
                          "construction_mode": "paragraph"})
          == "paragraph:paragraph")


def main() -> None:
    for name, fn in sorted((k, v) for k, v in globals().items()
                           if k.startswith("test_")):
        print(name)
        fn()
    print(f"{PASSED} checks passed")


if __name__ == "__main__":
    main()
