"""Direct pins for ebook alt-text and missing-picture edges (#699/#718).

`alt_attribute` must stay empty when there is nothing to say, truncate at
a word when long, and `shrink_pictures` must leave a missing PNG line
alone (no crash, no rewrite). Happy paths live in `test_export_epub.py`
(needs pandoc); these edges do not.

Hermetic: pure strings and a scratch folder, no pandoc.
Run: python3 tests/test_epub_alt_edges.py
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from authorlm.epub_finish import ALT_LIMIT, alt_attribute, shrink_pictures

PASSED = 0


def check(label: str, cond: bool, detail: object = "") -> None:
    global PASSED
    print(f"  [{'ok' if cond else 'FAIL'}] {label}"
          + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        raise AssertionError(label)
    PASSED += 1


def main() -> None:
    print("alt_attribute empty and length edges")
    check("nothing to say yields no attribute",
          alt_attribute("") == "" and alt_attribute(None) == "")
    check("a shape-only first sentence is passed over for the next",
          alt_attribute("A tall upright picture. A stone niche with a lamp.")
          == '{alt="A stone niche with a lamp."}')
    # One sentence past ALT_LIMIT (truncation runs on the chosen sentence).
    long = ("A carved niche holds a clay lamp that burns beside the stone "
            "lintel of the gate while the herdsman waits in the dust of "
            "the road that climbs past the wall and the olive trees toward "
            "the square where the padre stands with an open hand among the "
            "people who have gathered to hear him speak of the kingdom. ")
    attr = alt_attribute(long)
    inner = attr[len('{alt="'):-2]
    check("a long description is cut at a word under the limit",
          len(long.strip()) > ALT_LIMIT
          and attr.startswith('{alt="') and attr.endswith('"}')
          and inner.endswith("…") and len(inner) <= ALT_LIMIT,
          (len(long.strip()), len(inner), attr))
    check("quotes inside the description become single quotes",
          alt_attribute('He said "peace".') == "{alt=\"He said 'peace'.\"}")

    print("shrink_pictures leaves a missing file alone")
    root = Path(tempfile.mkdtemp(prefix="epub-alt-"))
    line = "![A lamp](missing-plate.png)\n"
    out, warnings = shrink_pictures(line, root)
    check("a missing PNG keeps its line and raises no warning",
          out == line and warnings == [], (out, warnings))

    print(f"{PASSED} checks passed")


if __name__ == "__main__":
    try:
        main()
    except AssertionError:
        sys.exit(1)
