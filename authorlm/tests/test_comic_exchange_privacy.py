"""Direct pins for the private-exchange verbatim gate helpers.

`check_strip` warns when a balloon keeps seven or more words from a
non-owner line in the strip's exchange. `exchange_lines` / `exchange_owner`
decide whose words are private; `_shared_run` finds the overlapping run.
A regression either flags the author's own words or lets a private quote
ship.

`test_comic.py` hits one CUJ path; open #730 pins email/phone/Prophet
stops, not these parsers. Hermetic: pure strings, no disk.
Run: python3 tests/test_comic_exchange_privacy.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from authorlm import comic

PASSED = 0


def check(label: str, cond: bool, detail: object = "") -> None:
    global PASSED
    print(f"  [{'ok' if cond else 'FAIL'}] {label}"
          + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        raise AssertionError(label)
    PASSED += 1


EXCHANGE = """\
topic: dawn
- A: a stranger (them)
- B: the author (owner)
A: God only Allah and nothing else ever
B: Then why the kettle
A: Warm it slowly before you pour
"""


def test_exchange_lines_and_owner() -> None:
    lines = comic.exchange_lines(EXCHANGE)
    check("speaker rows are letter + words, not the cast list",
          lines == [
              ("A", "God only Allah and nothing else ever"),
              ("B", "Then why the kettle"),
              ("A", "Warm it slowly before you pour"),
          ], lines)
    check("owner / me / author markers name the allowed speaker",
          comic.exchange_owner(EXCHANGE) == "B")
    check("(me) is accepted case-insensitively",
          comic.exchange_owner("- C: chinmay (Me)\nC: hello") == "C")
    check("no owner marker yields an empty label",
          comic.exchange_owner("- A: them\nA: words") == "")
    check("blank and non-dialogue rows are ignored",
          comic.exchange_lines("topic: x\n\nnot a line\na: lower case fails") == [])


def test_shared_run() -> None:
    private = "God only Allah and nothing else ever"
    check("seven matching words are returned as a run",
          comic._shared_run(
              "She said God only Allah and nothing else ever today",
              private) == "god only allah and nothing else ever")
    check("six words are under the threshold",
          comic._shared_run(
              "God only Allah and nothing else",
              private) is None)
    check("order and casing still match via word grams",
          comic._shared_run(
              "GOD ONLY ALLAH AND NOTHING ELSE EVER!",
              private) == "god only allah and nothing else ever")
    check("owner-side text alone does not match a stranger's private line",
          comic._shared_run("Then why the kettle please", private) is None)
    check("custom n=3 finds a shorter run",
          comic._shared_run("warm it slowly now", "Warm it slowly before you pour",
                            n=3) == "warm it slowly")


def main() -> None:
    for t in (test_exchange_lines_and_owner, test_shared_run):
        print(f"{t.__name__}:")
        t()
    print(f"ALL CHECKS PASSED ({PASSED})")


if __name__ == "__main__":
    try:
        main()
    except AssertionError:
        sys.exit(1)
