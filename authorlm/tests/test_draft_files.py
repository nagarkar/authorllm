"""`workflow.core.draft_files` / `source_text` (Sources list, #626).

A workflow may name only text files under the manuscript's `_drafts/`
folder. Wrong picks would send a chapter (or nothing) as "source material
outside the book", or refuse a nested draft the author listed. These pins
are pure filesystem edges the page CUJ does not walk.
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from authorlm.workflow import core


def check(label: str, cond: bool, detail: object = "") -> None:
    status = "ok" if cond else "FAIL"
    print(f"  [{status}] {label}"
          + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        raise AssertionError(label)


def _ms(root: Path) -> dict:
    return {"path": str(root)}


def test_draft_files_edges() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        check("no _drafts folder yields nothing",
              core.draft_files(_ms(root)) == [])

        drafts = root / "_drafts"
        drafts.mkdir()
        (drafts / "outline.md").write_text("A\n", encoding="utf-8")
        (drafts / "notes.TXT").write_text("B\n", encoding="utf-8")
        (drafts / "skip.py").write_text("x = 1\n", encoding="utf-8")
        nested = drafts / "set-aside"
        nested.mkdir()
        (nested / "passage.md").write_text("C\n", encoding="utf-8")
        (drafts / ".secret.md").write_text("hidden\n", encoding="utf-8")
        cache = drafts / "__pycache__"
        cache.mkdir()
        (cache / "x.md").write_text("no\n", encoding="utf-8")
        (root / "chapter.md").write_text("book\n", encoding="utf-8")

        got = core.draft_files(_ms(root))
        check("only .md/.txt under _drafts, nested included, sorted",
              got == ["_drafts/notes.TXT",
                      "_drafts/outline.md",
                      "_drafts/set-aside/passage.md"],
              got)
        check("book chapters outside _drafts are never listed",
              "chapter.md" not in got)
        check("dotfiles and __pycache__ are skipped",
              "_drafts/.secret.md" not in got
              and "_drafts/__pycache__/x.md" not in got)


def test_source_text() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        drafts = root / "_drafts"
        drafts.mkdir()
        (drafts / "outline.md").write_text("Outline body\n", encoding="utf-8")

        check("a listed draft yields its text",
              core.source_text(_ms(root), "_drafts/outline.md")
              == "Outline body\n")
        check("a name outside the drafts list is None (not read)",
              core.source_text(_ms(root), "chapter.md") is None)
        check("a path that escapes _drafts is None",
              core.source_text(_ms(root), "../etc/passwd") is None)
        check("a missing listed name is None once the file is gone",
              core.source_text(_ms(root), "_drafts/gone.md") is None)

        (drafts / "gone.md").write_text("soon\n", encoding="utf-8")
        check("the file is readable while it exists under _drafts",
              core.source_text(_ms(root), "_drafts/gone.md") == "soon\n")
        (drafts / "gone.md").unlink()
        check("gone from disk after listing would still refuse",
              core.source_text(_ms(root), "_drafts/gone.md") is None)


def main() -> None:
    for t in (test_draft_files_edges, test_source_text):
        print(f"{t.__name__}:")
        t()
    print("ALL CHECKS PASSED")


if __name__ == "__main__":
    main()
