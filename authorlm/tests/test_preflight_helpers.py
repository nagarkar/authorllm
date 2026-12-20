"""Direct pins for `preflight` publish-gate helpers (#717).

`test_preflight.py` exercises the CLI CUJ. This file pins the doors that
decide Notes, Contents and Spelling pairs without building an ebook:
duplicate note defs/uses, headings that belong out of the nav, and
spelling pairs that must ignore words inside tags.

Hermetic: dicts of text and fake epub pages, no pandoc, no network.
Run: python3 tests/test_preflight_helpers.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from authorlm import preflight

PASSED = 0


def check(label: str, cond: bool, detail: object = "") -> None:
    global PASSED
    print(f"  [{'ok' if cond else 'FAIL'}] {label}"
          + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        raise AssertionError(label)
    PASSED += 1


def main() -> None:
    print("notes: exactly once")
    notes = preflight.check_notes({
        "a.md": ("They walked.[^a][^a]\n\n"
                 "[^a]: One.\n[^a]: Two.\n"),
    })
    check("Notes is a problem when a mark is used twice and defined twice",
          notes.state == preflight.PROBLEM, notes)
    detail = "\n".join(notes.detail)
    check("a note written twice is named",
          "note [^a] is written 2 times" in detail, detail)
    check("a note used twice is named",
          "note [^a] is used 2 times" in detail, detail)
    clean = preflight.check_notes({"a.md": "Once.[^a]\n\n[^a]: One.\n"})
    check("a single use and definition is ok",
          clean.state == preflight.OK and clean.detail == [], clean)

    print("contents: printed headings only")
    book = {
        "nav": "Sermon One Hidden Title",
        "pages": {
            "EPUB/one.xhtml": "<h1>Sermon One</h1>",
            "EPUB/epi.xhtml": '<h1 class="unlisted">Epigraph</h1>',
            "EPUB/title.xhtml": '<h1 class="titlepage">The Book</h1>',
            "EPUB/plain.xhtml": '<h1 class="authorlm-heading-plain">Plain</h1>',
            "EPUB/hid.xhtml": '<h1 class="hidden">Hidden Title</h1>',
            "EPUB/miss.xhtml": "<h1>Missing Chapter</h1>",
        },
    }
    contents = preflight.check_contents(book)
    detail = "\n".join(contents.detail)
    check("Contents is a problem when a printed heading is missing",
          contents.state == preflight.PROBLEM, contents)
    check("a missing printed heading is named",
          "'Missing Chapter'" in detail, detail)
    check("unlisted, titlepage and plain headings are left out on purpose",
          "Epigraph" not in detail and "The Book" not in detail
          and "Plain" not in detail, detail)
    check("a hidden heading still needs its title in the nav",
          "Hidden Title" not in detail, detail)

    print("spelling pairs ignore tags")
    tagged = preflight.check_spelling_pairs({
        "a.md": ("They walked toward the gate.\n\n"
                 "[Illustration: A path towards the hill.]\n"),
    })
    check("toward inside an Illustration tag does not pair with prose toward",
          tagged.state == preflight.OK, tagged)
    mixed = preflight.check_spelling_pairs({
        "a.md": "toward the gate.\n",
        "b.md": "towards the hill.\n",
    })
    check("the same pair across files is a problem",
          mixed.state == preflight.PROBLEM
          and any("toward" in d and "towards" in d for d in mixed.detail),
          mixed)

    print(f"{PASSED} checks passed")


if __name__ == "__main__":
    try:
        main()
    except AssertionError:
        sys.exit(1)
