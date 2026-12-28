"""`style_page._text` / `_files` / `_law`: param coercion for writes, the
file list the levels view shows, and the card fields a law row carries
(sent channels, readonly default, retired replacement hook).

Wrong `_text` would write the string "None"; a `_files` miss drops an
attachment-only essay from the Style page; a wrong `_law` card would send
an illustration law through the prose channel or hide a default as editable.
Hermetic: temp workspace + DB for `_files`/`_law`; no model.
Run: python3 tests/test_style_page_helpers.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("AUTHORLM_CONFIG", "/nonexistent/authorlm-test/config.toml")
os.environ.setdefault("AUTHORLM_ENV", "/nonexistent/authorlm-test/.env")
os.environ.setdefault("AUTHORLM_CLIENT", "none")

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from authorlm import api, style_page, styles
from authorlm.db import Database, ko_fields

PASSED = 0


def check(label: str, cond: bool, detail: object = "") -> None:
    global PASSED
    status = "ok" if cond else "FAIL"
    print(f"  [{status}] {label}"
          + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        raise AssertionError(label)
    PASSED += 1


def test_text_coercion() -> None:
    check("missing key is None", style_page._text({}, "notes") is None)
    check("explicit None stays None",
          style_page._text({"notes": None}, "notes") is None)
    check("a string passes through",
          style_page._text({"notes": "keep"}, "notes") == "keep")
    check("an int becomes its str",
          style_page._text({"n": 3}, "n") == "3")
    check("empty string is kept (not None)",
          style_page._text({"notes": ""}, "notes") == "")


def test_files_disk_and_named() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        ms = root / "ms"
        ms.mkdir()
        (ms / "a.md").write_text("# A\n\nText.\n", encoding="utf-8")
        (ms / "b.md").write_text("# B\n\nMore.\n", encoding="utf-8")
        # Underscore dirs are invisible to observation; a named row may
        # still put one on the Style page's file list.
        db = Database(root / "authorlm.db")
        manuscript = dict(api.register_manuscript(db, "M", str(ms)))
        styles.create_guide(db, manuscript["id"], "House")
        on_disk = style_page._files(db, manuscript)
        check("disk markdown files are listed sorted",
              on_disk == ["a.md", "b.md"], on_disk)
        # A file-local law may name a path not yet on disk (api's door
        # refuses that; the table the page reads can still hold it).
        styles.add_element(db, manuscript["id"], "lexicon", "Only c.",
                           file="c.md")
        got = style_page._files(db, manuscript)
        check("a law-named file joins the list",
              got == ["a.md", "b.md", "c.md"], got)
        guide = styles.get_guide(db, manuscript["id"], "House")
        att = ko_fields("sa")
        att.update(manuscript_id=manuscript["id"], file="_drafts/note.md",
                   guide_id=guide["id"])
        db.insert("style_attachments", att)
        got = style_page._files(db, manuscript)
        check("an attachment-only path is listed even under _",
              "_drafts/note.md" in got and "c.md" in got, got)


def test_law_card_fields() -> None:
    row = {
        "id": "L1", "aspect": "lexicon", "statement": "Prefer short words.",
        "notes": "n", "status": "active", "version": 2,
        "created_at": "t", "created_by": "author", "overrides": None,
        "default": False, "file": None, "guide_id": "g",
    }
    card = style_page._law(None, row, "House", {"L1": ["a.md", "b.md"]},
                           {}, [])
    check("bound files and count",
          card["bound"] == ["a.md", "b.md"] and card["files"] == 2, card)
    check("prose aspect is sent on both channels",
          card["sent"] == ["style_law", "checklist"], card)
    check("chars counts the statement",
          card["chars"] == len(row["statement"]), card)
    check("active has no replacement", card["replacement"] is None)
    check("not a default → editable", card["readonly"] is False)

    illus = {**row, "id": "I1", "aspect": "illustration",
             "statement": "No faces."}
    illus_card = style_page._law(None, illus, "House", {}, {}, [])
    check("a non-prose aspect is checklist-only",
          illus_card["sent"] == ["checklist"], illus_card)

    default = {**row, "id": "default:dash", "default": True,
               "aspect": "formatting", "statement": "Closed em dash."}
    d_card = style_page._law(None, default, "workspace default", {}, {}, [])
    check("a default law is readonly", d_card["readonly"] is True)

    retired = {**row, "id": "R1", "status": "retired",
               "statement": "Old rule."}
    # No active successor → replacement None (known path needs history).
    r_card = style_page._law(None, retired, "House", {},
                             {"R1": []}, [])
    check("retired without successor has replacement None",
          r_card["status"] == "retired" and r_card["replacement"] is None,
          r_card)


def main() -> None:
    test_text_coercion()
    test_files_disk_and_named()
    test_law_card_fields()
    print(f"test_style_page_helpers: {PASSED} checks passed")


if __name__ == "__main__":
    main()
