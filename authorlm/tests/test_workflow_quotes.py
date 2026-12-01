"""Unit pins for `_quotes` (Where-text quotes that reopen a unit).

`test_workflow_revision` covers the page path that proposes reopening
accepted units after a revised letter. These pin the pure parser that
pulls quoted stretches of eight or more characters out of a finding's
Where line — wrong answers miss a curly-quoted passage or reopen on a
short fragment (#541 / #542 letter revision).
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


def test_quotes() -> None:
    check("empty or missing text yields no quotes",
          wp._quotes("") == [] and wp._quotes(None) == [])
    check("a short quoted run (under 8 chars) is ignored",
          wp._quotes('Where: "short" and "also"') == [])
    check("straight double quotes of 8+ chars are kept",
          wp._quotes('Where: "abcdefgh" near the end.') == ["abcdefgh"])
    check("curly double quotes are kept",
          wp._quotes("Where: “curlyquotehere” in the letter.")
          == ["curlyquotehere"])
    check("straight single quotes of 8+ chars are kept",
          wp._quotes("Where: 'singlequote' of the unit.")
          == ["singlequote"])
    check("inner whitespace collapses to one space",
          wp._quotes('Where: "alpha   beta  gamma"')
          == ["alpha beta gamma"])
    check("several long quotes are returned in order",
          wp._quotes('A "first quote here" and “second quote too”.')
          == ["first quote here", "second quote too"])


def main() -> None:
    for name, fn in sorted((k, v) for k, v in globals().items()
                           if k.startswith("test_")):
        print(name)
        fn()
    print(f"{PASSED} checks passed")


if __name__ == "__main__":
    main()
