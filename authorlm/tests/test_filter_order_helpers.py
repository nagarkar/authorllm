"""`workflow.context` manuscript-filter helpers (#647).

The filter step lists the manuscript's own filters with the standard
passes. Wrong order would run line/copy passes before a manuscript filter
that changes claims; a name collision with a standard pass must stay the
standard pass; a prelude filter must tell the engine no separate prelude
runs. The page CUJ covers the happy path; these pins are the pure edges.
Hermetic: temp library dirs and a manuscript `_filters/`, no engine.
Run: python3 tests/test_filter_order_helpers.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from authorlm import filters
from authorlm.workflow import context

PASSED = 0


def check(label: str, cond: bool, detail: object = "") -> None:
    global PASSED
    print(f"  [{'ok' if cond else 'FAIL'}] {label}"
          + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        raise AssertionError(label)
    PASSED += 1


def _libs(tmp: Path) -> None:
    wf = tmp / "workflow"
    wf.mkdir()
    (wf / "filters").mkdir()
    (wf / "order.toml").write_text(
        'order = ["cross-references", "plain-reader", "copyedit"]\n',
        encoding="utf-8")
    (tmp / "filter-lib").mkdir()
    os.environ[context.LIBRARY_ENV] = str(wf)
    os.environ[filters.LIBRARY_ENV] = str(tmp / "filter-lib")


def test_manuscript_filters_order_and_collisions() -> None:
    saved = {k: os.environ.get(k)
             for k in (context.LIBRARY_ENV, filters.LIBRARY_ENV)}
    try:
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            _libs(tmp)
            root = tmp / "MS"
            root.mkdir()
            own = root / "_filters"
            own.mkdir()
            (own / "storytelling.md").write_text(
                '---\nclass = "global"\nstate = "not used"\n---\n\n'
                "# Storytelling\n\nOne actor's turn.\n", encoding="utf-8")
            (own / "broken.md").write_text(
                "not a filter\n", encoding="utf-8")
            # Same name as a standard pass: must not be listed as own.
            (own / "copyedit.md").write_text(
                '---\nclass = "global"\nstate = "x"\n---\n\n'
                "# Local copyedit\n\nDo not list me as manuscript.\n",
                encoding="utf-8")
            ms = {"path": str(root)}

            listed = context.manuscript_filters(ms)
            check("own filters are listed; malformed and standard names are not",
                  [f["name"] for f in listed] == ["storytelling"]
                  and listed[0]["source"] == "manuscript"
                  and listed[0]["summary"].startswith("Storytelling"),
                  listed)
            order = context.filter_order(ms)
            check("own filters sit just before plain-reader",
                  order == ["cross-references", "storytelling",
                            "plain-reader", "copyedit"],
                  order)
            check("no manuscript yields the standard order alone",
                  context.filter_order(None)
                  == ["cross-references", "plain-reader", "copyedit"])
            check("no manuscript yields no own filters",
                  context.manuscript_filters(None) == [])

            # When plain-reader is absent, own filters go at the end.
            (Path(os.environ[context.LIBRARY_ENV]) / "order.toml").write_text(
                'order = ["cross-references", "copyedit"]\n', encoding="utf-8")
            check("without the anchor, own filters append",
                  context.filter_order(ms)
                  == ["cross-references", "copyedit", "storytelling"],
                  context.filter_order(ms))
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def test_filter_text_prelude_and_missing() -> None:
    saved = {k: os.environ.get(k)
             for k in (context.LIBRARY_ENV, filters.LIBRARY_ENV)}
    try:
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            _libs(tmp)
            # A standard pass in the workflow library wins over the manuscript.
            (Path(os.environ[context.LIBRARY_ENV]) / "filters"
             / "copyedit.md").write_text("STANDARD-COPYEDIT\n", encoding="utf-8")
            root = tmp / "MS"
            root.mkdir()
            own = root / "_filters"
            own.mkdir()
            (own / "copyedit.md").write_text(
                '---\nclass = "global"\nstate = "x"\n---\n\nLOCAL-COPYEDIT\n',
                encoding="utf-8")
            (own / "with-prelude.md").write_text(
                '---\nclass = "sequential"\nstate = "ledger"\n'
                'prelude = "pronunciations"\n---\n\n'
                "Say every name once.\n", encoding="utf-8")
            ms = {"path": str(root)}

            check("a workflow-library pass is preferred to the manuscript's",
                  context.filter_text(ms, "copyedit") == "STANDARD-COPYEDIT")
            body = context.filter_text(ms, "with-prelude")
            check("a prelude filter gets the no-separate-prelude note",
                  body is not None
                  and body.startswith("(In this workflow no separate prelude")
                  and "Say every name once." in body,
                  body)
            check("an unknown name is None",
                  context.filter_text(ms, "no-such") is None)
            check("without a manuscript, only the workflow library is read",
                  context.filter_text(None, "with-prelude") is None
                  and context.filter_text(None, "copyedit")
                  == "STANDARD-COPYEDIT")
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def main() -> None:
    for name in sorted(n for n in globals() if n.startswith("test_")):
        print(name)
        globals()[name]()
    print(f"{PASSED} checks passed")


if __name__ == "__main__":
    main()
