"""A comic strip file round-trips through its Doc tab byte for byte.

A strip's lines are separated by single newlines. Google's markdown import
reads a single newline as a space, so the first push of a real strip
(2026-12-24) landed each panel's picture tag and lines as one paragraph,
and the export could not give them back. The push now sends a strip's
single line breaks as hard breaks (`gdocs.strip_line_breaks`), escaping a
line markdown would read as a block, and `normalize_markdown` reads a hard
break in a strip file as a plain newline again.

The export side is modelled on what Google gives back: a hard break as two
trailing spaces (or a backslash), markdown marks at a line's start and
brackets escaped. The strip is made up. Hermetic.
Run: python3 tests/test_strip_doc_round_trip.py
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from authorlm import gdocs  # noqa: E402
from authorlm.normalize import is_strip_markdown, normalize_markdown  # noqa: E402

PASSED = 0


def check(label: str, cond: bool, detail: object = "") -> None:
    global PASSED
    assert cond, f"FAIL: {label}\n{detail}"
    PASSED += 1
    print(f"  ok: {label}")


STRIP = """# **#1 · The Kettle**

[Omit: all]
## Exchange
topic: tea at dawn
speakers:
- A: the one who wakes first
1. a numbered note
[/Omit]

[Omit: all]
## Review

- panel 1: the cold is clear.
- panel 2: the shout lands.
  - a nested note
verdict: keep it.
[/Omit]

[Strip: The Kettle | number: 1]
[Illustration: A kitchen at dawn. ⇢ kitchen-dawn.md | cast: ann, bob]
ANN: The kettle is *cold*.
BOB (shout): Then warm it!

[Illustration: Two cups on the table. ⇢ two-cups.md | cast: ann]
ANN: No. Not yet.
caption: Later.
[/Strip]
"""


def _google_export(imported: str, backslash: bool = False) -> str:
    """What Google's export gives back for the import bytes: each hard
    break as two trailing spaces (or a backslash), brackets, pipes and
    exclamation marks escaped, an escaped leading mark kept escaped."""
    paras = []
    for para in imported.split("\n\n"):
        # A paragraph that opens with a list item is a list; a line after a
        # hard break inside it is the item's continuation, which Google
        # exports indented under the item.
        if re.match(r"[ \t]*(?:[-*+]|\d+[.)])[ \t]", para):
            para = para.replace("\\\n", "\\\n  ")
        paras.append(para)
    text = "\n\n".join(paras)
    text = text.replace("\\\n", "\\\n" if backslash else "  \n")
    return re.sub(r"(?<!\\)([\[\]|!])", r"\\\1", text)


def test_import_bytes() -> None:
    print("the import bytes: single breaks become hard breaks")
    out = gdocs.strip_line_breaks(STRIP)
    check("a panel's tag and lines are joined by hard breaks",
          "cast: ann, bob]\\\nANN: The kettle is *cold*.\\\nBOB (shout)" in out, out)
    check("a heading or list line inside a section is escaped to stay a line",
          "[Omit: all]\\\n\\## Exchange\\\n" in out and "\\\n\\- A: the one" in out
          and "\\\n1\\. a numbered note" in out, out)
    check("blank lines between panels and sections stay paragraph breaks",
          "BOB (shout): Then warm it!\n\n[Illustration: Two cups" in out, out)
    check("the title heading is left as a heading", out.startswith("# **#1 · The Kettle**\n\n"))
    essay = "# Title\n\nOne line\nand its soft wrap.\n\n- a list\n- b\n"
    check("a file that is not a strip is untouched", gdocs.strip_line_breaks(essay) == essay)


def _push_bytes(text: str) -> str:
    """The import bytes `push_doc`'s rebuild hands Google."""
    return gdocs.escape_math(gdocs.escape_footnotes(
        gdocs.strip_line_breaks(text, strip=True) if is_strip_markdown(text)
        else gdocs.separate_tag_lines(text)))


def test_push_bytes_round_trip() -> None:
    print("the rebuild's bytes: the strip opener stays on the panel's line")
    sent = _push_bytes(STRIP)
    check("no blank line opens between [Strip: …] and the first picture tag",
          "number: 1]\\\n[Illustration:" in sent, sent)
    check("the rebuild reads back as the file",
          normalize_markdown(_google_export(sent)) == STRIP)
    chunk = "[Illustration: Two cups. ⇢ two-cups.md]\nANN: No.\n"
    check("a commented tab's changed paragraph goes with hard breaks too",
          gdocs.strip_line_breaks(chunk, strip=True)
          == "[Illustration: Two cups. ⇢ two-cups.md]\\\nANN: No.\n")
    check("...and not when the file is not a strip",
          gdocs.strip_line_breaks(chunk, strip=False) == chunk)


def test_list_paragraph() -> None:
    print("a paragraph that opens with a list stays a list")
    out = gdocs.strip_line_breaks(STRIP)
    check("its items stay native list items, nested one too",
          "- panel 1: the cold is clear.\n- panel 2: the shout lands.\n"
          "  - a nested note\\\n" in out, out)
    check("a line after the list is its last item's continuation",
          "  - a nested note\\\nverdict: keep it.\\\n[/Omit]" in out, out)
    wrapped = gdocs.strip_line_breaks(
        "[Strip: X]\n\n- one\nwraps on\n- two\n", strip=True)
    check("an item after a wrapped one is still a native item",
          wrapped == "[Strip: X]\n\n- one\\\nwraps on\n- two\n", repr(wrapped))
    check("the surgical push counts one unit per item, as the Doc does",
          gdocs._md_units("[Strip: X]\n\n- one\nwraps on\n- two\n")
          == ["[Strip: X]", "- one\nwraps on", "- two"],
          gdocs._md_units("[Strip: X]\n\n- one\nwraps on\n- two\n"))
    check("outside a list, what follows a break is kept",
          normalize_markdown("[Strip: X]\n\nANN: a\\\n  b\n") == "[Strip: X]\n\nANN: a\n  b\n",
          repr(normalize_markdown("[Strip: X]\n\nANN: a\\\n  b\n")))
    check("the continuation indent the export adds is not read back",
          normalize_markdown("[Strip: X]\n\n- a\\\n  b\n") == "[Strip: X]\n\n- a\nb\n",
          repr(normalize_markdown("[Strip: X]\n\n- a\\\n  b\n")))


def test_round_trip() -> None:
    print("the round trip: the export reads back as the file")
    for backslash in (False, True):
        back = normalize_markdown(_google_export(gdocs.strip_line_breaks(STRIP), backslash))
        check(f"byte-identical ({'backslash' if backslash else 'two-space'} breaks)",
              back == STRIP, back)
    check("normalizing the file itself changes nothing", normalize_markdown(STRIP) == STRIP)
    check("a strip is recognised by its [Strip] line, escaped or not",
          is_strip_markdown(STRIP) and is_strip_markdown(normalize_markdown(
              "\\[Strip: X \\| number: 1\\]\n")) and not is_strip_markdown("# Essay\n"))
    verse = "# Psalm\n\nThe line one,\\\nthe line two.\n"
    check("a verse stanza's hard break is kept outside a strip",
          normalize_markdown(verse) == verse)


def test_pull_guard() -> None:
    print("the pull guard: a tab whose panels ran together is not pulled")
    joined = re.sub(r"(?<=\S)\n(?=\S)", " ", STRIP)
    check("the strip as the 2026-12-24 push left a tab is a loss",
          gdocs.strip_would_be_lost(joined, STRIP))
    check("a strip block gone is a loss",
          gdocs.strip_would_be_lost(STRIP.replace("[Strip:", "Strip:"), STRIP))
    check("a changed word is an edit",
          not gdocs.strip_would_be_lost(STRIP.replace("Not yet", "Soon"), STRIP))
    check("a line added in a panel is an edit, for the resolves to judge",
          not gdocs.strip_would_be_lost(
              STRIP.replace("caption: Later.", "caption: Later.\nBOB: Ok."), STRIP))
    check("a file that is not a strip is never held",
          not gdocs.strip_would_be_lost("", "# An essay\n\nWords.\n"))


def test_resolve_holds_to_the_file() -> None:
    print("a resolve from the tab is held to the file's lines")
    from authorlm import passes
    typed = STRIP.replace("BOB (shout): Then warm it!", "ANN (shout): Then warm it!")
    final, _ = passes.final_text_from_marked(typed, written=[], kinds=("replace",))
    check("without the file, a speaker typed into the tab passes", final == typed)
    try:
        passes.final_text_from_marked(typed, written=[], kinds=("replace",),
                                      local=STRIP)
        raised = ""
    except ValueError as err:
        raised = str(err)
    check("with the file, the speaker change is stopped", "BOB" in raised
          and "Nothing was landed" in raised, raised)
    final, _ = passes.final_text_from_marked(
        STRIP.replace("Not yet", "Soon"), written=[], kinds=("replace",),
        local=STRIP)
    check("a word typed into the tab still lands", "Soon" in final)


def main() -> int:
    test_import_bytes()
    test_round_trip()
    test_list_paragraph()
    test_push_bytes_round_trip()
    test_pull_guard()
    test_resolve_holds_to_the_file()
    print(f"\n{PASSED} checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
