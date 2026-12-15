"""`workflow_page.sections` / `not_prose` edges (#648, #653).

Scene breaks become sections when there are no subheadings; the walk by
paragraph passes over illustrations, scene breaks and [Omit] notes without
shifting later labels. The page CUJs cover the happy path; these pins are
the pure cuts that would mis-label a walk already under way.
Run: python3 tests/test_sections_not_prose.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from authorlm import workflow_page

PASSED = 0


def check(label: str, cond: bool, detail: object = "") -> None:
    global PASSED
    print(f"  [{'ok' if cond else 'FAIL'}] {label}"
          + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        raise AssertionError(label)
    PASSED += 1


def test_sections_from_scene_breaks() -> None:
    text = ("# Title\n\n"
            "First scene.\n\n"
            "---\n\n"
            "Second scene.\n\n"
            "***\n\n"
            "Third.\n\n"
            "* * *\n\n"
            "Last.\n")
    secs = workflow_page.sections(text)
    check("title dropped; every break form cuts; break lines are in none",
          secs == ["First scene.", "Second scene.", "Third.", "Last."]
          and not any("---" in s or "***" in s or "* * *" in s for s in secs),
          secs)
    check("consecutive breaks drop the empty middle",
          workflow_page.sections("A\n\n---\n\n---\n\nB\n") == ["A", "B"])
    check("neither subheadings nor breaks yields no sections",
          workflow_page.sections("# T\n\nOnly paragraphs.\n\nMore.\n") == [])
    headed = ("# T\n\nIntro\n\n## One\n\nBody\n\n---\n\nStill one\n\n## Two\n\nB\n")
    check("subheadings win over scene breaks in the same essay",
          workflow_page.sections(headed)
          == ["Intro", "## One\n\nBody\n\n---\n\nStill one", "## Two\n\nB"],
          workflow_page.sections(headed))
    used, parts = workflow_page.units_of(
        "# T\n\nA\n\n---\n\nB\n", "section")
    check("section unit keeps sections when breaks alone cut the essay",
          used == "section" and parts == ["A", "B"], (used, parts))
    used, parts = workflow_page.units_of("# T\n\nOnly.\n", "section")
    check("section falls back to paragraph with neither cut",
          used == "paragraph" and parts == ["Only."], (used, parts))


def test_not_prose_edges() -> None:
    parts = [
        "[Illustration: a hill. | cast: maya]",
        "[Figure: a map.]",
        "[Image: cover]",
        "---",
        "***",
        "[Omit: all]",
        "A note.",
        "[/Omit]",
        "Prose.",
        "[Omit: one] inside [/Omit]",
    ]
    got = workflow_page.not_prose(parts)
    check("illustration / figure / image / breaks / omit spans are skipped",
          got == [
              "an illustration", "an illustration", "an illustration",
              "a scene break", "a scene break",
              "a note inside [Omit]", "a note inside [Omit]",
              "a note inside [Omit]",
              "",
              "a note inside [Omit]",
          ], got)
    # Unclosed Omit: everything after the open is still a note, so a walk
    # does not treat trailing prose as engine work (and labels stay put).
    open_omit = workflow_page.not_prose(
        ["[Omit: draft]", "Still a note.", "Also a note."])
    check("an unclosed [Omit] keeps swallowing until the essay ends",
          open_omit == ["a note inside [Omit]"] * 3, open_omit)


def main() -> None:
    for name in sorted(n for n in globals() if n.startswith("test_")):
        print(name)
        globals()[name]()
    print(f"{PASSED} checks passed")


if __name__ == "__main__":
    main()
