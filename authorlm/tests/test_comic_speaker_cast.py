"""Direct pins for speaker→cast mapping and balloon staging order.

`speaker_cast` decides which cast id a balloon's speaker name is, so
check_strip and spoken_lines agree with `[names]` in series.toml.
`staging` feeds the image model the left-to-right cast order the page
uses to place unmoved balloons. A wrong map flags a legal speaker or
puts a balloon over the wrong head.

Hermetic: pure dicts/lists, no disk.
Run: python3 tests/test_comic_speaker_cast.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from authorlm import comic
from authorlm.comic_page import staging

PASSED = 0


def check(label: str, cond: bool, detail: object = "") -> None:
    global PASSED
    print(f"  [{'ok' if cond else 'FAIL'}] {label}"
          + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        raise AssertionError(label)
    PASSED += 1


def test_speaker_cast() -> None:
    series = {"names": {"Ann": "ann", "Father Tom": "padre"}}
    check("[names] maps case-insensitively",
          comic.speaker_cast(series, "ANN") == "ann")
    check("a multi-word mapped name keeps its cast id",
          comic.speaker_cast(series, "  father tom ") == "padre")
    check("an unmapped name lowercases and hyphenates spaces",
          comic.speaker_cast(series, "Herds Man") == "herds-man")
    check("missing [names] still hyphenates",
          comic.speaker_cast({}, "Bob Smith") == "bob-smith")


def test_staging() -> None:
    check("one cast member needs no staging line",
          staging(["ann"]) == "")
    check("empty cast is empty", staging([]) == "")
    check("two or more list left-to-right for the image model",
          staging(["ann", "bob", "padre"])
          == "From left to right in the picture: the ann, the bob, the padre.")


def main() -> None:
    for t in (test_speaker_cast, test_staging):
        print(f"{t.__name__}:")
        t()
    print(f"ALL CHECKS PASSED ({PASSED})")


if __name__ == "__main__":
    try:
        main()
    except AssertionError:
        sys.exit(1)
