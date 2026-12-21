"""Direct pins for style-sheet measurement helpers (#714/#717).

`style_sheet` with no author notes is built from `measure` / `_prose` /
`_habit`. A false capital, a counted heading, or a muddled habit line
sends a proofreader the wrong book style.

`test_service_exports.py` covers the export CUJ (needs pandoc). This file
pins the pure counters.

Hermetic: in-memory page objects, no pandoc, no network.
Run: python3 tests/test_service_export_measure.py
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace as NS

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from authorlm.service_exports import _habit, _prose, measure

PASSED = 0


def check(label: str, cond: bool, detail: object = "") -> None:
    global PASSED
    print(f"  [{'ok' if cond else 'FAIL'}] {label}"
          + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        raise AssertionError(label)
    PASSED += 1


def main() -> None:
    print("_prose keeps running text only")
    pages = [NS(text=(
        "# Sermon\n\n"
        "Jung said. The Dead came back.\n\n"
        "![A lamp](_illustrations/a.png)\n\n"
        "[Illustration: A clay lamp…]\n\n"
        "Naught was given, well-worn road.\n"
    ), title="One")]
    prose = _prose(pages)
    check("headings, pictures and tags are left out",
          prose == ["Jung said. The Dead came back.",
                    "Naught was given, well-worn road."], prose)

    print("measure counts capitals, old forms and hyphens")
    found = measure(pages)
    check("a mid-sentence capital is listed with its lower count",
          ("Dead", 1, 0) in found["capitals"], found["capitals"])
    check("an old form is listed",
          ("naught", 1) in found["old_forms"], found["old_forms"])
    check("a hyphenated compound is listed lowercased",
          ("well-worn", 1) in found["hyphens"], found["hyphens"])
    check("headings and picture lines do not inflate the word count",
          found["words"] == 11, found["words"])

    print("_habit names one style, mixed styles, or silence")
    check("only the first habit",
          _habit(3, 0, "curly", "straight") == "curly, throughout (3)")
    check("only the second habit",
          _habit(0, 2, "curly", "straight") == "straight, throughout (2)")
    check("both habits ask the proofreader to query",
          _habit(1, 1, "curly", "straight")
          == "curly 1 time(s), straight 1 time(s): please query")
    check("neither habit",
          _habit(0, 0, "curly", "straight") == "does not come up")

    print(f"{PASSED} checks passed")


if __name__ == "__main__":
    try:
        main()
    except AssertionError:
        sys.exit(1)
