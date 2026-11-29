"""Unit pins for changes._unit_lines: paragraph-placed findings → file lines.

#570 renamed `_dash_rows` to `_unit_lines` and broadened it past em-dashes
to every lint finding placed by paragraph only (style checks too). EmDash
and OmitTests cover the happy path through the board; these pin the edges
— a finding that already has a line, a zero/OOR unit, a missing opening,
a multi-line paragraph — so a drift cannot silently point at line 1 of
the wrong paragraph once omit regions blank the text.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from authorlm import changes  # noqa: E402
from authorlm.lint import Finding  # noqa: E402

PASSED = 0


def check(label: str, cond: bool, detail: object = "") -> None:
    global PASSED
    print(f"  [{'ok' if cond else 'FAIL'}] {label}"
          + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        raise AssertionError(label)
    PASSED += 1


def finding(code: str, unit: int, quote: str, line: int = 0) -> Finding:
    return Finding(code=code, severity="warning", unit=unit, quote=quote,
                   message="place", ref="aside", line=line)


def test_unit_lines() -> None:
    text = ("# Title\n\n"
            "First paragraph stays plain.\n\n"
            "The miller — a patient man — waited for the thaw.\n\n"
            "He walked — slowly — to market — alone — that spring.\n")

    # Units are 1-based non-empty blocks: title, plain, miller, walked.
    found = [
        finding("em-dash", 3, "The miller — a patient man — waited for the thaw."),
        finding("em-dash-stack", 4, "He walked — slowly — to market — alone — that spring."),
        finding("long-sentence", 3, "The miller — a patient man — waited for the thaw."),
        finding("em-dash", 3, "already placed", line=9),
        finding("em-dash", 0, "no unit"),
        finding("em-dash", 99, "nowhere"),
    ]
    lines = changes._unit_lines(text, found)
    check("em-dash maps to the paragraph's line",
          lines.get(0) == 5, lines)
    check("em-dash-stack maps too",
          lines.get(1) == 7, lines)
    check("a style finding without a line is mapped the same way",
          lines.get(2) == 5, lines)
    check("a finding that already carries a line is left alone",
          3 not in lines, lines)
    check("unit 0 and past the last paragraph are skipped",
          4 not in lines and 5 not in lines, lines)

    # Opening words that do not appear → fall back to the paragraph's first line.
    miss = [finding("em-dash", 3, "ZZZ not in the paragraph at all")]
    lines = changes._unit_lines(text, miss)
    check("a missing opening falls back to the paragraph start",
          lines.get(0) == 5, lines)

    # Multi-line paragraph: opening on a later line (unit 2 = body).
    multi = ("# T\n\n"
             "Lead-in sentence stays above.\n"
             "The miller — a patient man — waited.\n")
    found = [finding("long-sentence", 2,
                     "The miller — a patient man — waited.")]
    lines = changes._unit_lines(multi, found)
    check("opening on a later line of the paragraph is counted",
          lines.get(0) == 4, lines)

    # Empty quote: no opening match → paragraph start (not a false hit).
    empty = [finding("em-dash", 3, "")]
    lines = changes._unit_lines(text, empty)
    check("an empty quote falls back to the paragraph start",
          lines.get(0) == 5, lines)


def main() -> None:
    test_unit_lines()
    print(f"\n{PASSED} checks passed")


if __name__ == "__main__":
    main()
