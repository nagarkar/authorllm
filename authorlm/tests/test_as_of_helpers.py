"""Pure edges of `as_of.py` that `test_export_as_of` does not pin.

`export --as-of` (#654) rebuilds a past day's manuscript from version
history. Wrong path copying, naming, or next-version lookup would export
today's assets into the wrong place, overwrite today's file, or hide how
wide a history gap is. These checks are hermetic: a scratch database and
filesystem, no network, no model.
Run: python3 tests/test_as_of_helpers.py
"""
from __future__ import annotations

import datetime
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from authorlm import as_of, revisions
from authorlm.db import Database

PASSED = 0


def check(label: str, cond: bool, detail: object = "") -> None:
    global PASSED
    print(f"  [{'ok' if cond else 'FAIL'}] {label}"
          + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        raise AssertionError(label)
    PASSED += 1


def test_dated_name() -> None:
    day = datetime.date(2026, 8, 2)
    check("stem keeps its suffix, day in the middle",
          as_of.dated_name("Little.md", day) == "Little as of 2026-08-02.md")
    check("a bare stem still gets the day",
          as_of.dated_name("Little", day) == "Little as of 2026-08-02")
    check("docx keeps its extension",
          as_of.dated_name("Book.docx", day) == "Book as of 2026-08-02.docx")


def test_paths_in_settings() -> None:
    text = (
        'reference_docx = "_exports/ref.docx"\n'
        'cover = "_pictures/cover.png"\n'
        'title = "A Book"\n'
        'url = "https://example.com/x.png"\n'
        'abs = "/tmp/outside.docx"\n'
        'bare = "ref.docx"\n'
    )
    got = as_of._paths_in_settings(text)
    check("only relative paths with a slash are copied",
          got == ["_exports/ref.docx", "_pictures/cover.png"], got)
    check("broken TOML yields no paths, not an error",
          as_of._paths_in_settings("not = [toml") == [])


def test_write_folder_and_manuscript_as_of() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        root = tmp / "live"
        root.mkdir()
        (root / "_pictures").mkdir()
        (root / "_pictures" / "cover.png").write_bytes(b"PNG")
        exports = root / "_exports"
        exports.mkdir()
        (exports / "settings.toml").write_text(
            'reference_docx = "_exports/ref.docx"\n'
            'cover = "_pictures/cover.png"\n'
            'title = "Live"\n', encoding="utf-8")
        (exports / "ref.docx").write_bytes(b"DOCX")

        db = Database(tmp / "authorlm.db")
        early = {"toc.toml": '[[chapter]]\nfile = "wood.md"\n\n'
                             '[[chapter]]\nfile = "gone.md"\n\n',
                 "wood.md": "# Wood\n\nWas.\n"}
        later = {"toc.toml": '[[chapter]]\nfile = "wood.md"\n\n',
                 "wood.md": "# Wood\n\nNow.\n"}
        v1 = revisions.record_version(db, "m-1", early, None, "test")
        v2 = revisions.record_version(db, "m-1", later, None, "test")
        # Pin the clock so as-of and next-version are deterministic.
        db.conn.execute(
            "UPDATE manuscript_versions SET created_at = ? WHERE id = ?",
            ("2026-08-01T12:00:00Z", v1["id"]))
        db.conn.execute(
            "UPDATE manuscript_versions SET created_at = ? WHERE id = ?",
            ("2026-10-05T12:00:00Z", v2["id"]))
        db.conn.commit()

        past = as_of.manuscript_as_of(db, {"id": "m-1", "name": "Little"},
                                     datetime.date(2026, 8, 2))
        check("the August version is chosen, and the next one is named",
              past.version_no == 1
              and past.next_version_at == "2026-10-05T12:00:00Z"
              and past.files == {"wood.md": "# Wood\n\nWas.\n"}
              and past.missing == ["gone.md"],
              (past.version_no, past.next_version_at, past.files, past.missing))
        check("a day with no later version leaves next_version_at empty",
              as_of.manuscript_as_of(
                  db, {"id": "m-1", "name": "Little"},
                  datetime.date(2026, 10, 6)).next_version_at is None)

        folder = tmp / "scratch"
        as_of.write_folder(past, root, folder)
        check("toc and listed files are written; missing ones are not invented",
              (folder / "toc.toml").read_text(encoding="utf-8") == past.toc_text
              and (folder / "wood.md").read_text(encoding="utf-8")
              == "# Wood\n\nWas.\n"
              and not (folder / "gone.md").exists())
        check("today's settings and named export assets are copied",
              (folder / "_exports" / "settings.toml").is_file()
              and (folder / "_exports" / "ref.docx").read_bytes() == b"DOCX")
        check("other _ folders are linked, not copied, so pictures stay live",
              (folder / "_pictures").is_symlink()
              and (folder / "_pictures" / "cover.png").read_bytes() == b"PNG")
        check("a day before any version is declined",
              _raises(lambda: as_of.manuscript_as_of(
                  db, {"id": "m-1", "name": "Little"},
                  datetime.date(2026, 7, 1)), "no version recorded"))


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
