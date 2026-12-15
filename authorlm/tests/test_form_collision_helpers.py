"""Pure edges of `gdocs.form_collision` and `likeness` (#667).

Staging beside open forms trusts these gates: a twin replacement, a
repeated paragraph after a local edit, an addition after a form-bearing
paragraph, and a replace that overlaps an open form must all be held.
`likeness` picks the closest reworded span for reconcile. Wrong answers
would plant two open forms on the same words, or refuse a clear one.
Hermetic: a synthetic `in_place_view` dict and plain strings; no Doc.
Run: python3 tests/test_form_collision_helpers.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from authorlm import form_grammar, gdocs

PASSED = 0


def check(label: str, cond: bool, detail: object = "") -> None:
    global PASSED
    print(f"  [{'ok' if cond else 'FAIL'}] {label}"
          + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        raise AssertionError(label)
    PASSED += 1


def _view(paragraphs: list[str], *, to_tab: dict[int, int] | None = None,
          ambiguous: set[int] | None = None) -> dict:
    forms_at = {}
    for k, p in enumerate(paragraphs, 1):
        found = form_grammar.pending_forms(p)
        if found:
            forms_at[k] = found
    return {
        "paragraphs": paragraphs,
        "to_tab": to_tab if to_tab is not None else {
            i: i for i in range(1, len(paragraphs) + 1)},
        "ambiguous": ambiguous or set(),
        "forms_at": forms_at,
    }


def test_form_collision_twin_and_overlap() -> None:
    view = _view([
        "Lead.",
        "<<Twin line.>>{{First twin, changed.}}",
        "The quick <<brown fox>>{{red fox}} jumps.",
    ])
    twin = gdocs.form_collision(view, "replace", 1, old="Twin line.")
    check("a replace of words another open form already replaces is held",
          twin is not None and "same words" in twin, twin)
    overlap = gdocs.form_collision(
        view, "replace", 3, old="quick brown fox jumps")
    check("a replace whose span overlaps an open form is held",
          overlap is not None and "overlaps an open form" in overlap,
          overlap)
    clear = gdocs.form_collision(view, "replace", 3, old="The quick")
    check("a replace whose first occurrence is clear of every form goes in",
          clear is None, clear)
    check("local_n 0 (head of file) is never a collision",
          gdocs.form_collision(view, "replace", 0, old="Twin line.") is None)


def test_form_collision_insert_and_mapping() -> None:
    # An addition is placed after its anchor paragraph: if that paragraph
    # itself holds an open form (a replace marked in it), the addition
    # cannot be found plainly later.
    view = _view([
        "<<Beta is to be replaced.>>{{Beta, replaced.}}",
        "Gamma opens.",
        "{{An open addition.}}",
        "Delta stays.",
    ])
    held = gdocs.form_collision(view, "insert", 1)
    check("an addition after a paragraph that holds an open form is held",
          held is not None and "holds an open form" in held, held)
    check("an addition after a clear paragraph goes in",
          gdocs.form_collision(view, "insert", 2) is None)

    ahead = _view(["Old wording in the tab."], to_tab={})
    local = gdocs.form_collision(ahead, "insert", 1)
    check("a paragraph edited locally since the tab was written is held",
          local is not None and "edited in the file" in local, local)

    amb = _view(["Twin.", "Other.", "Twin."], to_tab={}, ambiguous={1, 3})
    why = gdocs.form_collision(amb, "replace", 3, old="Twin.")
    check("a repeated paragraph left unmapped is held as ambiguous",
          why is not None and "more than once" in why, why)

    empty = _view(["Plain paragraph."], to_tab={1: 1})
    check("a paragraph with no open forms is clear for replace and insert",
          gdocs.form_collision(empty, "replace", 1, old="Plain") is None
          and gdocs.form_collision(empty, "insert", 1) is None)


def test_likeness_words_over_letters() -> None:
    reorder = gdocs.likeness("the child or the painting",
                             "the painting or the child")
    letters = gdocs.likeness("abcdefghij", "jihgfedcba")
    check("reordered shared words still read close",
          reorder > 0.5, reorder)
    check("shared letters alone do not",
          letters < 0.2, letters)
    check("identical passages are 1",
          gdocs.likeness("Alpha opens.", "Alpha opens.") == 1.0)
    check("empty against empty is the character ratio alone (no words)",
          gdocs.likeness("", "") == 0.5)


def main() -> None:
    for name in sorted(n for n in globals() if n.startswith("test_")):
        print(name)
        globals()[name]()
    print(f"{PASSED} checks passed")


if __name__ == "__main__":
    main()
