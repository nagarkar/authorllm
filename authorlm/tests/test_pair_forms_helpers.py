"""Pure edges of `gdocs.pair_forms` / `foreign_form_starts` / anchors (#667).

Resolve, ruling and withdraw all pair every open record of a file at once.
Wrong priority would claim another producer's form, leave the exact
match unpaired while taking a reworded neighbour, or treat two stacked
additions as following different paragraphs. The CUJ in
`test_form_anchors.py` covers the Doc road; these pins are the pairing
matrix with no Doc, no database, no model.
Run: python3 tests/test_pair_forms_helpers.py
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


def _rec(rid: str, *, old: str = "", new: str = "",
         anchor: str | None = None) -> dict:
    row = {"id": rid, "proposed_old": old, "proposed_new": new}
    if anchor is not None:
        row["meta"] = {"anchor_text": anchor}
    return row


def test_insertion_form_anchor_stacks() -> None:
    marked = "Gamma opens.\n\n{{First.}}\n\n{{Second.}}\n\nTail.\n"
    forms = form_grammar.pending_forms(marked)
    check("two stacked additions both name the paragraph above them",
          [gdocs.insertion_form_anchor(marked, f["start"]) for f in forms]
          == ["Gamma opens.", "Gamma opens."], forms)
    check("an addition at the head of the tab has an empty anchor",
          gdocs.insertion_form_anchor("{{At head.}}\n\nBody.\n", 0) == "")


def test_pair_forms_replace_exact_then_rendered() -> None:
    marked = ("Lead.\n\n<<*Alpha*.>>{{Alpha, fixed.}}\n\n"
              "<<Beta.>>{{Beta, fixed.}}\n")
    exact = _rec("r-star", old="*Alpha*.", new="Alpha, fixed.")
    by_render = _rec("r-plain", old="Alpha.", new="Alpha, fixed.")
    beta = _rec("r-beta", old="Beta.", new="Beta, fixed.")
    pairs = gdocs.pair_forms([exact, beta], marked)
    check("a replace pairs on its old half byte for byte first",
          pairs["r-star"]["old"] == "*Alpha*."
          and pairs["r-beta"]["old"] == "Beta.",
          {k: v["old"] for k, v in pairs.items()})
    # Same form, proposed without the markdown marks: rendered_text matches.
    pairs = gdocs.pair_forms([by_render, beta], marked)
    check("then a replace pairs when the Doc's rendered old half matches",
          pairs["r-plain"]["old"] == "*Alpha*."
          and "r-beta" in pairs,
          {k: v["old"] for k, v in pairs.items()})


def test_pair_forms_insert_priority() -> None:
    # Exact text anywhere beats a rewording at the form's own anchor, so a
    # form that moved still finds its record before a neighbour claims it.
    marked = ("Alpha.\n\n{{Beta's words.}}\n\nBeta.\n")
    almost = _rec("alpha", new="Alpha almost Beta's words.", anchor="Alpha.")
    exact = _rec("beta", new="Beta's words.", anchor="Beta.")
    pairs = gdocs.pair_forms([almost, exact], marked)
    check("exact text claims its form even when its anchor moved",
          list(pairs) == ["beta"]
          and pairs["beta"]["new"] == "Beta's words.",
          {k: v["new"] for k, v in pairs.items()})

    # Legacy records (no anchor_text) only take forms left after every
    # anchored exact and rewording claim.
    marked = ("Gamma opens.\n\n{{First thought.}}\n\n"
              "{{Second thought, reworded.}}\n\n"
              "Delta.\n\n{{Legacy only.}}\n")
    first = _rec("i1", new="First thought.", anchor="Gamma opens.")
    second = _rec("i2", new="Second thought.", anchor="Gamma opens.")
    legacy = _rec("leg", new="was anything")
    pairs = gdocs.pair_forms([first, second, legacy], marked)
    check("anchored exact and rewording claim before a legacy record",
          pairs["i1"]["new"] == "First thought."
          and pairs["i2"]["new"] == "Second thought, reworded."
          and pairs["leg"]["new"] == "Legacy only.",
          {k: v["new"] for k, v in pairs.items()})


def test_pair_forms_reworded_additions_at_one_anchor() -> None:
    marked = ("Gamma opens.\n\n{{First thought.}}\n\n"
              "{{Second thought, reworded.}}\n")
    first = _rec("i1", new="First thought.", anchor="Gamma opens.")
    second = _rec("i2", new="Second thought.", anchor="Gamma opens.")
    pairs = gdocs.pair_forms([first, second], marked)
    check("exact text at the shared anchor pairs before any rewording",
          pairs["i1"]["new"] == "First thought.")
    check("the remaining form pairs with the closest record at that anchor",
          pairs["i2"]["new"] == "Second thought, reworded.",
          {k: v["new"] for k, v in pairs.items()})


def test_foreign_form_starts_leaves_theirs_alone() -> None:
    marked = ("Gamma opens.\n\n{{Ours.}}\n\n{{Theirs.}}\n")
    own = [_rec("o", new="Ours.", anchor="Gamma opens.")]
    foreign = [_rec("f", new="Theirs.", anchor="Gamma opens.")]
    starts = gdocs.foreign_form_starts(marked, own, foreign)
    theirs = next(f for f in form_grammar.pending_forms(marked)
                  if f["new"] == "Theirs.")
    check("foreign_form_starts names only the other producer's form starts",
          starts == {theirs["start"]}, starts)
    check("no foreign records yields an empty set",
          gdocs.foreign_form_starts(marked, own, []) == set())


def test_anchor_index_nearest_of_twins() -> None:
    paras = ["Lead.", "Twin line.", "Middle.", "Twin line.", "Tail."]
    check("of two identical paragraphs, the one nearest the staging hint wins",
          gdocs.anchor_index(paras, "Twin line.", hint=4) == 4
          and gdocs.anchor_index(paras, "Twin line.", hint=1) == 2)
    check("a missing anchor names the paragraph that is gone",
          _raises(lambda: gdocs.anchor_index(paras, "Nowhere."),
                  "no longer in the file"))
    check("paragraph_core strips outer whitespace",
          gdocs.paragraph_core("  Alpha opens.  \n") == "Alpha opens.")


def _raises(fn, needle: str) -> bool:
    try:
        fn()
    except LookupError as err:
        return needle in str(err)
    return False


def main() -> None:
    for name in sorted(n for n in globals() if n.startswith("test_")):
        print(name)
        globals()[name]()
    print(f"{PASSED} checks passed")


if __name__ == "__main__":
    main()
