"""Direct pins for `comic._seen` (#726/#729): strip image-model directions
from a panel prompt before it becomes alt text.

`test_comic.py` already checks one keep/Preserve path through `alt_text`.
This file pins the other art-direction openers and the semicolon cut, so a
screen reader never hears composition instructions.

Hermetic: pure strings, no disk, no network, no model.
Run: python3 tests/test_comic_seen.py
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


def main() -> None:
    print("art-direction sentences drop; what is drawn stays")
    check("Leave / Make room / No words openers are cut",
          comic._seen("Leave the sky empty. Make room for the balloon. "
                      "No words in the picture. A lamp burns.")
          == "A lamp burns.")
    check("an open-space-for-balloons clause is cut",
          comic._seen("Open space above for the balloons. The herdsman smiles.")
          == "The herdsman smiles.")
    check("a keep-clause after a semicolon is cut, the drawing stays",
          comic._seen("The padre extends a hand; keep that corner free of detail.")
          == "The padre extends a hand.")
    check("a non-direction clause after a semicolon is kept whole",
          comic._seen("The herdsman turns; the padre waits beside him.")
          == "The herdsman turns; the padre waits beside him.")
    check("a prompt that is only directions becomes empty",
          comic._seen("Preserve open space above for the balloons.") == "")

    print(f"{PASSED} checks passed")


if __name__ == "__main__":
    try:
        main()
    except AssertionError:
        sys.exit(1)
