"""Lint-page meta helpers: Doc sync metadata, toc.toml read, owner-only
gate.

`_row_meta` is what the sync log stores for held/withdrawn/in-doc state;
a wrong JSON shape makes the page show the wrong Doc status. `_toc` /
`_owner_only` decide whether an automated lint write may touch a file
marked `edits = "owner"`. Hermetic: temp manuscript folder; no Doc.
Run: python3 tests/test_lint_meta_helpers.py
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

os.environ["AUTHORLM_CONFIG"] = "/nonexistent/authorlm-test/config.toml"
os.environ["AUTHORLM_ENV"] = "/nonexistent/authorlm-test/.env"
os.environ["AUTHORLM_CLIENT"] = "none"

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from authorlm import lint_page  # noqa: E402

PASSED = 0


def check(label: str, cond: bool, detail: object = "") -> None:
    global PASSED
    print(f"  [{'ok' if cond else 'FAIL'}] {label}"
          + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        raise AssertionError(label)
    PASSED += 1


def test_row_meta() -> None:
    check("doc alone is a JSON object with only doc",
          json.loads(lint_page._row_meta("held")) == {"doc": "held"})
    check("a reason is included only when given",
          json.loads(lint_page._row_meta("withdrawn", "forms out"))
          == {"doc": "withdrawn", "reason": "forms out"})
    check("an empty reason is omitted (not stored as empty string)",
          "reason" not in json.loads(lint_page._row_meta("in-doc", "")))
    check("replaced and queued round-trip as the page writes them",
          json.loads(lint_page._row_meta("replaced"))["doc"] == "replaced"
          and json.loads(lint_page._row_meta("queued"))["doc"] == "queued")


def test_toc_and_owner_only() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        manuscript = {"path": str(root)}
        check("missing toc.toml reads as empty",
              lint_page._toc(manuscript) == "")
        check("no toc means no owner-only file",
              lint_page._owner_only(manuscript, "ch1.md") is None)

        (root / "toc.toml").write_text(
            '[[chapter]]\nfile = "hand.md"\nedits = "owner"\n\n'
            '[[chapter]]\nfile = "open.md"\n',
            encoding="utf-8")
        check("toc.toml text is returned as written",
              'edits = "owner"' in lint_page._toc(manuscript)
              and "open.md" in lint_page._toc(manuscript))
        why = lint_page._owner_only(manuscript, "hand.md")
        check("an owner-edits file is refused with a reason",
              why is not None and 'edits = "owner"' in why
              and "hand.md" in why, why)
        check("a basename match also refuses",
              lint_page._owner_only(manuscript, "part/hand.md") is not None)
        check("an ordinary chapter is allowed",
              lint_page._owner_only(manuscript, "open.md") is None)

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        # Unreadable path: directory named toc.toml cannot be read as text.
        (root / "toc.toml").mkdir()
        check("an unreadable toc.toml is treated as empty",
              lint_page._toc({"path": str(root)}) == "")


def main() -> None:
    for name, fn in sorted((k, v) for k, v in globals().items()
                           if k.startswith("test_")):
        print(name)
        fn()
    print(f"{PASSED} checks passed")


if __name__ == "__main__":
    main()
