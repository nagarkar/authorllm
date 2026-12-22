"""Google Doc tab format request edges (`tab_format.py`).

`test_resume_format.py` covers the resume stylesheet's happy path. These
pin the helpers that decide whether a tab write is a no-op, whether a
coloured heading is cleared to plain, and whether adjacent list items
share one request — a wrong merge or a missed pageSize rewrites the tab
on every push.
"""
from __future__ import annotations

import copy
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from authorlm import tab_format  # noqa: E402

PASSED = 0


def check(label: str, cond: bool, detail: object = "") -> None:
    global PASSED
    print(f"  [{'ok' if cond else 'FAIL'}] {label}"
          + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        raise AssertionError(label)
    PASSED += 1


def test_pt_and_page_request() -> None:
    check("_pt ignores a non-dict", tab_format._pt(72) is None)
    check("_pt reads magnitude", tab_format._pt({"magnitude": 36, "unit": "PT"}) == 36.0)
    have = {"pageSize": {"width": {"magnitude": 612, "unit": "PT"},
                         "height": {"magnitude": 792, "unit": "PT"}},
            "marginTop": {"magnitude": 72, "unit": "PT"}}
    style = {"page": (612.0, 792.0), "margins": {"top": 36.0}}
    only_margin = tab_format._page_request(have, "t1", style)
    check("a matching page size is left out of the write",
          "pageSize" not in only_margin[0]["updateDocumentStyle"]["documentStyle"]
          and "marginTop" in only_margin[0]["updateDocumentStyle"]["documentStyle"],
          only_margin)
    wrong = copy.deepcopy(have)
    wrong["pageSize"]["width"]["magnitude"] = 500
    with_page = tab_format._page_request(wrong, "t1", style)
    check("a wrong page size is rewritten",
          "pageSize" in with_page[0]["updateDocumentStyle"]["documentStyle"],
          with_page)
    check("an already matching style asks for nothing",
          tab_format._page_request(
              {**have, "marginTop": {"magnitude": 36, "unit": "PT"}},
              "t1", style) == [])


def test_plain_headings_clear_colour() -> None:
    tab = {"namedStyles": {"styles": [
        {"namedStyleType": "HEADING_1",
         "textStyle": {"fontSize": {"magnitude": 20, "unit": "PT"},
                       "bold": True,
                       "foregroundColor": {"color": {
                           "rgbColor": {"red": 0.2, "green": 0.2, "blue": 0.8}}}},
         "paragraphStyle": {}}]}}
    style = {"headings": {1: 16}, "bold_headings": True, "plain_headings": True,
             "heading_space_before": 4}
    reqs = tab_format._named_requests(tab, "t1", style)
    named = reqs[0]["updateNamedStyle"]["namedStyle"]
    check("plain_headings writes an empty rgb so Google drops the colour",
          named["textStyle"]["foregroundColor"]
          == {"color": {"rgbColor": {}}}, named)
    check("bold stays when bold_headings is set and the tab already has it",
          "bold" not in named["textStyle"], named)


def test_paragraph_requests_merge_and_skip() -> None:
    style = {"list_indent": 18, "heading_space_before": 4, "space_after": 1.5,
             "line_spacing": 100}
    tab = {"body": {"content": [
        {"startIndex": 0, "endIndex": 1},  # no paragraph
        {"startIndex": 1, "endIndex": 1, "paragraph": {
            "paragraphStyle": {"namedStyleType": "HEADING_1"}}},  # empty span
        {"startIndex": 1, "endIndex": 10, "paragraph": {
            "paragraphStyle": {"namedStyleType": "HEADING_1",
                               "spaceAbove": {"magnitude": 20, "unit": "PT"}}}},
        {"startIndex": 10, "endIndex": 20, "paragraph": {
            "bullet": {"listId": "l1", "nestingLevel": 0},
            "paragraphStyle": {"namedStyleType": "NORMAL_TEXT"}}},
        {"startIndex": 20, "endIndex": 30, "paragraph": {
            "bullet": {"listId": "l1", "nestingLevel": 0},
            "paragraphStyle": {"namedStyleType": "NORMAL_TEXT"}}},
        {"startIndex": 30, "endIndex": 40, "paragraph": {
            "bullet": {"listId": "l1", "nestingLevel": 1},
            "paragraphStyle": {"namedStyleType": "NORMAL_TEXT"}}},
    ]}}
    reqs = tab_format._paragraph_requests(tab, "t1", style)
    ranges = [(r["updateParagraphStyle"]["range"]["startIndex"],
               r["updateParagraphStyle"]["range"]["endIndex"]) for r in reqs]
    check("empty and non-paragraph items are skipped; adjacent level-0 "
          "list items share one request",
          ranges == [(1, 10), (10, 30), (30, 40)], ranges)
    heading = reqs[0]["updateParagraphStyle"]["paragraphStyle"]
    check("a heading gets its own spacing and line spacing",
          heading.get("spaceAbove") == {"magnitude": 4, "unit": "PT"}
          and heading.get("spaceBelow") == {"magnitude": 1.5, "unit": "PT"}
          and heading.get("lineSpacing") == 100, heading)
    nested = reqs[2]["updateParagraphStyle"]["paragraphStyle"]
    check("a nested list item indents two steps with a hang of 13 pt max",
          nested["indentStart"]["magnitude"] == 36
          and nested["indentFirstLine"]["magnitude"] == 23, nested)


def main() -> int:
    print("_pt and page request")
    test_pt_and_page_request()
    print("plain headings")
    test_plain_headings_clear_colour()
    print("paragraph merge and skip")
    test_paragraph_requests_merge_and_skip()
    print(f"ALL CHECKS PASSED ({PASSED})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
