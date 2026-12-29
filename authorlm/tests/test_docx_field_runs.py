"""`docx_style._field_runs` / `running_header_paragraph`: the PAGE field
OOXML that publishing headers embed.

A broken field silently drops page numbers in every Shunn/plain export
header. Hermetic — pure string pins, no pandoc, no zip.
Run: python3 tests/test_docx_field_runs.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from authorlm import docx_style  # noqa: E402
from authorlm.docx_style import _field_runs, running_header_paragraph  # noqa: E402

PASSED = 0


def check(label: str, cond: bool, detail: object = "") -> None:
    global PASSED
    print(f"  [{'ok' if cond else 'FAIL'}] {label}"
          + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        raise AssertionError(label)
    PASSED += 1


def test_field_runs_page_sequence() -> None:
    bare = _field_runs("")
    check("begin / instrText PAGE / separate / placeholder / end, in order",
          bare.index('fldCharType="begin"')
          < bare.index("> PAGE </w:instrText>")
          < bare.index('fldCharType="separate"')
          < bare.index("<w:t>1</w:t>")
          < bare.index('fldCharType="end"'),
          bare)
    check("five runs when rPr is empty",
          bare.count("<w:r>") == 5 and bare.count("</w:r>") == 5, bare)

    styled = _field_runs("<w:rPr><w:b/></w:rPr>")
    check("each run carries the same rPr when given",
          styled.count("<w:rPr><w:b/></w:rPr>") == 5, styled)
    check("instrText still holds a spaced PAGE instruction",
          "> PAGE </w:instrText>" in styled, styled)


def test_running_header_paragraph() -> None:
    got = running_header_paragraph("Author / ", " / Title")
    check("right-aligned paragraph with spacing",
          'w:jc w:val="right"' in got
          and 'w:spacing w:after="0"' in got, got)
    check("before and after text wrap the PAGE field",
          got.index("Author / ") < got.index("> PAGE </w:instrText>")
          < got.index(" / Title"), got)
    check("text is XML-escaped",
          "&amp;" in running_header_paragraph("A & B", "")
          and "&lt;" in running_header_paragraph("", "1 < 2"),
          running_header_paragraph("A & B", "1 < 2"))
    empty = running_header_paragraph("", "")
    check("empty before/after still emit the PAGE field alone",
          "> PAGE </w:instrText>" in empty
          and empty.count("<w:t") == 1,  # the "1" placeholder only
          empty)


def main() -> None:
    for name, fn in sorted((k, v) for k, v in globals().items()
                           if k.startswith("test_")):
        print(name)
        fn()
    print(f"{PASSED} checks passed")


if __name__ == "__main__":
    main()
