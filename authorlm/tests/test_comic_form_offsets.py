"""Direct pins for strip-form placement helpers (#761).

`offset_of` / `paragraph_at` turn a live balloon into a Doc form anchor;
`find_recorded` refuses a line whose speaker or kind moved; `has_tag`
keeps bracketed tags out of balloons. A wrong offset stages a form on
the wrong paragraph; a loose find_recorded merges into a renumbered line.

`test_strip_forms.py` covers the doors; these pure helpers are unnamed
there. Hermetic: one made-up strip string, no Doc, no network.
Run: python3 tests/test_comic_form_offsets.py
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


STRIP = """# **#1 · The Kettle**

[Omit: all]
## Exchange
topic: tea
[/Omit]

[Strip: The Kettle | number: 1]
[Illustration: A kitchen. ⇢ kitchen.md | cast: ann, bob]
![](_illustrations/kitchen-01.png)
ANN: The kettle is cold.
BOB: Then warm it.

[Illustration: The stove. ⇢ stove.md | cast: bob]
![](_illustrations/stove-01.png)
BOB (shout): No.
"""


def test_has_tag() -> None:
    check("a footnote tag in words is caught",
          comic.has_tag("see [Footnote: aside] here") is True)
    check("a closing omit tag is caught",
          comic.has_tag("done [/Omit]") is True)
    check("plain words are clean",
          comic.has_tag("The kettle is cold.") is False)
    check("empty / None are clean",
          comic.has_tag("") is False and comic.has_tag(None) is False)
    check("a bare bracket is not a tag",
          comic.has_tag("array[0] index") is False)


def test_offset_and_paragraph() -> None:
    lines = comic.live_lines(STRIP)
    check("live lines are the two speech rows then the shout",
          [(ln["speaker"], ln["words"]) for ln in lines]
          == [("ANN", "The kettle is cold."),
              ("BOB", "Then warm it."),
              ("BOB", "No.")],
          [(ln["speaker"], ln["words"]) for ln in lines])
    first = lines[0]
    off = comic.offset_of(STRIP, first)
    check("offset lands on the first character of the words",
          STRIP[off:off + len(first["words"])] == first["words"],
          repr(STRIP[off:off + 20]))
    mid = comic.offset_of(STRIP, first, at=4)
    check("`at` walks into the words",
          STRIP[mid:mid + 6] == "kettle", repr(STRIP[mid:mid + 10]))

    k, before = comic.paragraph_at(STRIP, off)
    check("paragraph_at is 1-based and returns text up to pos",
          k >= 1 and before.endswith("ANN: ") and "kettle" not in before,
          (k, before[-40:]))
    try:
        comic.paragraph_at(STRIP, len(STRIP) + 5)
        check("past-end raises", False)
    except ValueError as e:
        check("past-end names the offset", "offset" in str(e), e)


def test_find_recorded() -> None:
    lines = comic.live_lines(STRIP)
    bob = lines[1]
    where = comic.line_identity(bob)
    found = comic.find_recorded(STRIP, where)
    check("matching speaker and kind find the same line",
          found is not None and found["words"] == "Then warm it.", found)

    moved = dict(where, speaker="ANN")
    check("a moved speaker is refused",
          comic.find_recorded(STRIP, moved) is None)

    wrong_kind = dict(where, kind="thought")
    check("a changed kind is refused",
          comic.find_recorded(STRIP, wrong_kind) is None)

    missing = dict(where, n=99)
    check("a missing line number is refused",
          comic.find_recorded(STRIP, missing) is None)


def test_shape_change() -> None:
    after_words = STRIP.replace("The kettle is cold.", "The kettle went cold.")
    check("word-only edits are allowed",
          comic.shape_change(STRIP, after_words) is None)

    after_speaker = STRIP.replace("ANN: The kettle is cold.",
                                  "CAROL: The kettle is cold.")
    msg = comic.shape_change(STRIP, after_speaker)
    check("a speaker change is stopped with a reason",
          isinstance(msg, str) and msg, msg)

    check("dropping the strip block is stopped",
          comic.shape_change(STRIP, "# just a title\n\nProse.") is not None)


def main() -> None:
    for t in (test_has_tag, test_offset_and_paragraph, test_find_recorded,
              test_shape_change):
        print(f"{t.__name__}:")
        t()
    print(f"ALL CHECKS PASSED ({PASSED})")


if __name__ == "__main__":
    try:
        main()
    except AssertionError:
        sys.exit(1)
