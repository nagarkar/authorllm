"""`normalize_markdown` on a comic strip: only a list paragraph drops the
continuation indent Google puts after a hard break (#763). A non-list
paragraph keeps that indent; a non-strip file is unchanged by this rule.

Wrong scope would flatten verse/dialogue indents on every strip break, or
leave list continuations looking like nested items on read-back. Pure
text; no Doc fake.
Run: python3 tests/test_normalize_strip_list.py
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

os.environ.setdefault("AUTHORLM_CONFIG", "/nonexistent/authorlm-test/config.toml")
os.environ.setdefault("AUTHORLM_ENV", "/nonexistent/authorlm-test/.env")
os.environ.setdefault("AUTHORLM_CLIENT", "none")

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from authorlm.normalize import is_strip_markdown, normalize_markdown

PASSED = 0


def check(label: str, cond: bool, detail: object = "") -> None:
    global PASSED
    status = "ok" if cond else "FAIL"
    print(f"  [{status}] {label}"
          + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        raise AssertionError(label)
    PASSED += 1


def test_strip_detection() -> None:
    check("a [Strip:] line marks a strip",
          is_strip_markdown("[Strip: demo]\n\nHi.\n") is True)
    check("ordinary prose is not a strip",
          is_strip_markdown("# Title\n\n- item\n") is False)


def test_list_continuation_indent_dropped() -> None:
    src = ("[Strip: demo]\n\n"
           "- first line  \n"
           "  continued\n\n"
           "1. numbered  \n"
           "\tmore\n")
    got = normalize_markdown(src)
    check("bullet list continuation loses export indent",
          "- first line\ncontinued" in got, got)
    check("numbered list continuation loses export indent",
          "1. numbered\nmore" in got, got)


def test_non_list_keeps_indent() -> None:
    src = ("[Strip: demo]\n\n"
           "Plain line  \n"
           "  kept indent\n")
    got = normalize_markdown(src)
    check("a non-list strip paragraph keeps the continuation indent",
          "Plain line\n  kept indent" in got, got)


def test_non_strip_unchanged_by_list_rule() -> None:
    src = ("# Essay\n\n"
           "- first line  \n"
           "  continued\n")
    got = normalize_markdown(src)
    # Without the strip gate, _STRIP_BREAK does not run; the hard-break
    # rewrite also skips an indented continuation, so the indent remains
    # and trailing spaces on the opener are stripped.
    check("a non-strip list keeps its continuation indent",
          "- first line\n  continued" in got, got)


def main() -> None:
    test_strip_detection()
    test_list_continuation_indent_dropped()
    test_non_list_keeps_indent()
    test_non_strip_unchanged_by_list_rule()
    print(f"test_normalize_strip_list: {PASSED} checks passed")


if __name__ == "__main__":
    main()
