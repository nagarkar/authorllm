"""`workflow_page.summary_freshness`: the Refresh summaries button only
rebuilds essays on the instance's Aware list that are not also Reference,
Voice, Also-edit, or the essay under edit (those are sent whole).

A regression that forgot the subtract would rebuild the whole book for a
workflow that reads two essays (2026-12-04). Hermetic: `summaries.status`
is stubbed; no model, no network.
Run: python3 tests/test_summary_freshness.py
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from unittest import mock

os.environ.setdefault("AUTHORLM_CONFIG", "/nonexistent/authorlm-test/config.toml")
os.environ.setdefault("AUTHORLM_ENV", "/nonexistent/authorlm-test/.env")
os.environ.setdefault("AUTHORLM_CLIENT", "none")

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from authorlm import workflow_page

PASSED = 0


def check(label: str, cond: bool, detail: object = "") -> None:
    global PASSED
    status = "ok" if cond else "FAIL"
    print(f"  [{status}] {label}"
          + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        raise AssertionError(label)
    PASSED += 1


def _inst(**kw) -> dict:
    base = {
        "file": "chapter.md",
        "aware": ["chapter.md", "one.md", "two.md", "voice.md", "ref.md",
                  "edit.md"],
        "reference": ["ref.md"],
        "voice": ["voice.md"],
        "edit": ["edit.md"],
    }
    base.update(kw)
    return base


def _rows(*pairs: tuple[str, str]) -> list[dict]:
    return [{"file": f, "state": state} for f, state in pairs]


def test_excludes_whole_and_own_file() -> None:
    status = _rows(
        ("chapter.md", "stale"),
        ("one.md", "stale"),
        ("two.md", "missing"),
        ("voice.md", "stale"),
        ("ref.md", "missing"),
        ("edit.md", "stale"),
        ("other.md", "stale"),  # not on aware
    )
    with mock.patch("authorlm.summaries.status", return_value=status):
        got = workflow_page.summary_freshness(None, {}, _inst())
    check("only aware essays that are not whole-sent are counted",
          got["total"] == 2, got)
    check("stale lists the aware-only stale file",
          got["stale"] == ["one.md"], got)
    check("missing lists the aware-only missing file",
          got["missing"] == ["two.md"], got)


def test_empty_aware_and_missing_edit_key() -> None:
    with mock.patch("authorlm.summaries.status",
                    return_value=_rows(("one.md", "fresh"))):
        got = workflow_page.summary_freshness(
            None, {}, _inst(aware=["chapter.md"], reference=[], voice=[],
                            edit=None))
    check("no aware-only essays → total 0", got == {
        "total": 0, "stale": [], "missing": []}, got)
    # edit key absent (older instance row): treated as empty.
    inst = _inst(aware=["one.md", "chapter.md"], reference=[], voice=[])
    del inst["edit"]
    with mock.patch("authorlm.summaries.status",
                    return_value=_rows(("one.md", "stale"),
                                       ("chapter.md", "stale"))):
        got = workflow_page.summary_freshness(None, {}, inst)
    check("missing edit key still excludes the instance file",
          got == {"total": 1, "stale": ["one.md"], "missing": []}, got)


def test_fresh_rows_count_but_are_not_listed() -> None:
    with mock.patch("authorlm.summaries.status",
                    return_value=_rows(("one.md", "fresh"),
                                       ("two.md", "upstream_stale"))):
        got = workflow_page.summary_freshness(
            None, {}, _inst(aware=["one.md", "two.md"], reference=[],
                            voice=[], edit=[]))
    check("fresh and other states still raise total",
          got["total"] == 2, got)
    check("only stale/missing fill the todo lists",
          got["stale"] == [] and got["missing"] == [], got)


def main() -> None:
    test_excludes_whole_and_own_file()
    test_empty_aware_and_missing_edit_key()
    test_fresh_rows_count_but_are_not_listed()
    print(f"test_summary_freshness: {PASSED} checks passed")


if __name__ == "__main__":
    main()
