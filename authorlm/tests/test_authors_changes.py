"""Unit pins for `_authors_changes` (save-as-shown of a partial change).

`test_workflow_changes` covers the page verbs end-to-end. These pin the
pure door that turns the editor's whole-unit text back into a change
list: a lone replace or cut shown as the unit with the change in place
must keep the change's own span (Rebirth p3:c1, #586), an edit inside
or around that span must widen only as far as the text actually moves,
and every other shape falls through to `_with_text`.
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


def change(kind: str, original: str = "", text: str = "",
           where: str = "", quote: str = "") -> dict:
    return {"kind": kind, "original": original, "where": where,
            "quote": quote, "text": text}


def test_as_shown_keeps_the_span() -> None:
    # The form shows the whole unit with the change in place; saving that
    # text must not turn the change into a whole-unit replace (which
    # repeated the untouched sentences when applied: Rebirth p3:c1).
    before = "Alpha stays. Beta changes. Gamma stays."
    ch = [change("replace", original="Beta changes.", text="Beta tighter.")]
    shown = "Alpha stays. Beta tighter. Gamma stays."
    got = wp._authors_changes(ch, shown, before, shown)
    buggy = wp._with_text(ch, shown)
    check("saving as shown keeps the change's own span",
          got == [change("replace", original="Beta changes.",
                         text="Beta tighter.")], got)
    check("…and that is not the whole-unit text under the same original",
          buggy[0]["text"] == shown and got[0]["text"] != shown,
          {"got": got, "with_text": buggy})


def test_edit_inside_and_around_the_span() -> None:
    before = "The second paragraph."
    ch = [change("replace", original="second", text="2nd")]
    shown = "The 2nd paragraph."
    inside = wp._authors_changes(ch, "The 2nd short paragraph.", before, shown)
    check("an edit inside the span rewrites only that span's text",
          inside == [change("replace", original="second",
                            text="2nd short")], inside)
    around = wp._authors_changes(
        ch, "Then the 2nd paragraph, rewritten.", before, shown)
    check("an edit reaching outside widens the original to what moved",
          around == [change("replace", original=" second paragraph",
                            text="n the 2nd paragraph, rewritten")],
          around)


def test_cut_as_shown_and_fallthroughs() -> None:
    before = "The first paragraph."
    cut = [change("cut", original=" first")]
    shown = "The paragraph."
    got = wp._authors_changes(cut, shown, before, shown)
    check("a cut shown as the unit becomes a replace of the cut stretch",
          got == [change("replace", original=" first ", text=" ")], got)

    insert = [change("insert", where="after", quote=before, text="New.")]
    check("an insert falls through to _with_text (keeps kind and anchor)",
          wp._authors_changes(insert, "New words.", before, "New.")
          == [change("insert", where="after", quote=before, text="New words.")])

    many = [change("replace", original="first", text="1st"),
            change("cut", original=" paragraph")]
    check("several changes collapse through _with_text to one whole replace",
          wp._authors_changes(many, "All new.", before, shown)
          == [change("replace", text="All new.")])

    check("a missing before falls through to _with_text",
          wp._authors_changes(cut, "kept", "", shown)
          == [change("replace", original=" first", text="kept")])
    check("a shown text that does not match the unit's head/tail falls through",
          wp._authors_changes(cut, "totally other", before, "not the unit")
          == [change("replace", original=" first", text="totally other")])


def main() -> None:
    for name, fn in sorted((k, v) for k, v in globals().items()
                           if k.startswith("test_")):
        print(name)
        fn()
    print(f"{PASSED} checks passed")


if __name__ == "__main__":
    main()
