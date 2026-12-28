"""`forms_page._paragraph_around` / `_paragraph_before`: the Merge-forms
card places a ruling relative to the blank-line paragraph around a form
span, reading every other form in that paragraph as its old half.

A wrong before/after would restage a widened edit onto the wrong neighbour
or leave a form's old half visible beside the author's words. Pure text
helpers; no DB, no Google.
Run: python3 tests/test_forms_paragraph_helpers.py
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

os.environ.setdefault("AUTHORLM_CONFIG", "/nonexistent/authorlm-test/config.toml")
os.environ.setdefault("AUTHORLM_ENV", "/nonexistent/authorlm-test/.env")
os.environ.setdefault("AUTHORLM_CLIENT", "none")

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from authorlm.form_grammar import render_insertion, render_pending
from authorlm.forms_page import _paragraph_around, _paragraph_before

PASSED = 0


def check(label: str, cond: bool, detail: object = "") -> None:
    global PASSED
    status = "ok" if cond else "FAIL"
    print(f"  [{status}] {label}"
          + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        raise AssertionError(label)
    PASSED += 1


def test_around_plain_span() -> None:
    text = "Alpha.\n\nBeta middle Gamma.\n\nDelta."
    start = text.index("middle")
    end = start + len("middle")
    before, after = _paragraph_around(text, start, end)
    check("before is the paragraph prefix", before == "Beta ", before)
    check("after is the paragraph suffix", after == " Gamma.", after)
    check("span at file start has empty before",
          _paragraph_around("TARGET alone.", 0, 6) == ("", " alone."))
    check("span at file end has empty after",
          _paragraph_around("only TARGET", 5, 11) == ("only ", ""))


def test_around_reads_sibling_forms_as_old() -> None:
    form = render_pending("old words", "new words")
    para = f"Lead {form} trail and TARGET here."
    text = f"Prev.\n\n{para}\n\nNext."
    start = text.index("TARGET")
    end = start + len("TARGET")
    before, after = _paragraph_around(text, start, end)
    check("a sibling replace form collapses to its old half in before",
          before == "Lead old words trail and ", before)
    check("suffix after the span is plain", after == " here.", after)
    # Two forms, span between them.
    left = render_pending("LEFT", "left-new")
    right = render_pending("RIGHT", "right-new")
    mid = f"{left} MID {right}"
    text2 = f"Head.\n\n{mid}\n\nTail."
    start = text2.index("MID")
    end = start + 3
    before, after = _paragraph_around(text2, start, end)
    check("before holds the left form's old half", before == "LEFT ", before)
    check("after holds the right form's old half", after == " RIGHT", after)


def test_before_anchor_paragraph() -> None:
    text = "Alpha.\n\nBeta middle.\n\nDelta."
    start = text.index("middle")
    check("paragraph before a mid-paragraph offset is that paragraph's head",
          _paragraph_before(text, start) == "Beta",
          _paragraph_before(text, start))
    check("offset at file start has empty before",
          _paragraph_before(text, 0) == "")
    # An addition's anchor: the paragraph that ends before the insert.
    ins = render_insertion("Inserted para.")
    text2 = f"One.\n\nTwo.\n\n{ins}\n\nThree."
    at_ins = text2.index("{{")
    check("before an insertion form is the prior paragraph",
          _paragraph_before(text2, at_ins) == "Two.",
          _paragraph_before(text2, at_ins))
    # After strip_pending, the insertion paragraph itself is empty.
    at_three = text2.index("Three")
    check("before the next paragraph, a pure insertion collapses to empty",
          _paragraph_before(text2, at_three) == "",
          repr(_paragraph_before(text2, at_three)))


def main() -> None:
    test_around_plain_span()
    test_around_reads_sibling_forms_as_old()
    test_before_anchor_paragraph()
    print(f"test_forms_paragraph_helpers: {PASSED} checks passed")


if __name__ == "__main__":
    main()
