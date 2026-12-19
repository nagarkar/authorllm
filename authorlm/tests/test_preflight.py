"""`export preflight` (`authorlm/preflight.py`): the checks on a book
before it is published.

A clean book passes with every check named; each kind of fault is found
and named where it stands (a note mark with no note, a word spelled two
ways, an editor's mark on a reader's page, a file that differs from its
Doc tab); a check that could not be made says so and is not counted as
passed; any problem fails the run.

Hermetic: a scratch workspace, pandoc locally, no network, no model.
Run: python3 tests/test_preflight.py
"""
from __future__ import annotations

import shutil
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

import test_passes  # noqa: E402,F401  (pins config/.env away from the real ones)

from test_export_docx_format import check, run  # noqa: E402

CLEAN = {
    "title.md": "# **The Whole Book**\n",
    "one.md": "# Sermon One\n\nThey walked toward the gate.[^a]\n\n[^a]: A note.\n",
    "two.md": "# Sermon Two\n\nA well-worn road led toward the hill.\n",
}
TOC = "".join(f'[[chapter]]\nfile = "{name}"\n\n' for name in CLEAN)


def state(out: str, name: str) -> str:
    for line in out.splitlines():
        if line.startswith(name + ":"):
            return line.split(":", 1)[1].strip()
    return "(no line)"


def main() -> int:
    if shutil.which("pandoc") is None:
        print("SKIP: pandoc not installed")
        return 0
    tmp = Path(tempfile.mkdtemp())
    try:
        ws, ms = tmp / "ws", tmp / "ws" / "Book"
        ms.mkdir(parents=True)
        for name, text in CLEAN.items():
            (ms / name).write_text(text, encoding="utf-8")
        (ms / "toc.toml").write_text(TOC, encoding="utf-8")
        w = ["--workspace", str(ws)]
        run(w + ["init", "--name", "Book", "--path", str(ms), "--extraction", "off"])
        run(w + ["manuscript", "set", "--author", "Ada Q. Writer",
                 "--copyright-owner", "Ada Q. Writer"])
        run(w + ["export", "set", "title", "The Whole Book"])

        print("a clean book")
        code, out = run(w + ["export", "preflight"])
        for name in ("Tags and math", "Notes", "Build", "Leftovers",
                     "Contents", "Spelling pairs"):
            check(f"{name}: ok", state(out, name) == "ok", out)
        check("a book with no Doc says the Doc was not checked, not that it passed",
              state(out, "Doc") == "not checked", out)
        check("a book with no cover or publisher is told so",
              state(out, "Identity") == "problem"
              and "the ebook has no cover" in out
              and "the ebook has no publisher" in out, out)
        check("and the run fails on it", code == 1 and "problem(s)" in out, out)

        print("faults in the text")
        (ms / "one.md").write_text(
            "# Sermon One\n\nThey walked towards the gate.[^a][^b]\n\n"
            "A wellworn step. TODO check this.\n\n"
            "[^a]: A note.\n\n[^c]: A note nobody reads.\n", encoding="utf-8")
        code, out = run(w + ["export", "preflight"])
        check("a note mark with no note, and a note never used, are named",
              state(out, "Notes") == "problem"
              and "one.md: note mark [^b] has no note" in out
              and "one.md: note [^c] is never used" in out, out)
        check("a word spelled two ways is named with where each stands",
              state(out, "Spelling pairs") == "problem"
              and "'toward' (1 in two.md) and 'towards' (1 in one.md)" in out, out)
        check("a compound hyphenated in one place and closed in another is named",
              "'well-worn' (1 in two.md) and 'wellworn' (1 in one.md)" in out, out)
        check("an editor's mark on a reader's page is named",
              state(out, "Leftovers") == "problem" and "'TODO'" in out, out)
        check("the run fails", code == 1, out)

        print("a part of the book")
        code, out = run(w + ["export", "preflight", "--chapters", "two"])
        check("only that part is checked: the other file's faults are not reported",
              state(out, "Notes") == "ok" and state(out, "Spelling pairs") == "ok"
              and "Checked: two.md" in out, out)
        code, out = run(w + ["export", "preflight", "--watermark", "X"])
        check("an option that does not apply is turned away by name",
              code != 0 and "--watermark does not go with export preflight" in out, out)

        print("the Doc")
        from authorlm import preflight
        from authorlm.cli import _manuscript, _open_db
        import argparse
        args = argparse.Namespace(workspace=str(ws), manuscript=None)
        db = _open_db(args)
        man = _manuscript(db, args)

        def doc_state(name: str) -> str:
            if name == "title.md":
                raise LookupError("no tab")
            return "doc_ahead" if name == "two.md" else "unchanged"

        result = preflight.run(db, man, doc_state=doc_state)
        doc = next(c for c in result["checks"] if c.name == "Doc")
        check("a file that differs from its Doc tab is a problem, named",
              doc.state == preflight.PROBLEM and "two.md: doc ahead" in doc.detail, doc)
        check("a file with no tab is named beside it",
              "title.md has no tab in the Doc" in doc.detail, doc)
        print("ALL PASS")
        return 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except AssertionError:
        sys.exit(1)
