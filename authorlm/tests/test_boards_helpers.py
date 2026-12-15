"""Boards helpers that the page suite leaves open (`boards.py`).

`test_boards.py` covers create/match/HTTP. These pin the edges that
mis-date a past version, under-count a billed run's thinking tokens,
lose a board on essay rename, or report the wrong Not-done total after
a match.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import time
from pathlib import Path

os.environ["AUTHORLM_CONFIG"] = "/nonexistent/authorlm-test/config.toml"
os.environ["AUTHORLM_ENV"] = "/nonexistent/authorlm-test/.env"
os.environ["AUTHORLM_CLIENT"] = "none"

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from authorlm import api, boards, docs  # noqa: E402
from authorlm.db import Database  # noqa: E402

PASSED = 0

NOW = """# Ethics

You can save the child or the Rembrandt from the burning house.

Kindness is the shortest road between two people.
"""

AUG = """# Morals

The burning house: whom do you save, the child or the painting?

![A house on fire](house.png)
"""


def check(label: str, cond: bool, detail: object = "") -> None:
    global PASSED
    print(f"  [{'ok' if cond else 'FAIL'}] {label}"
          + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        raise AssertionError(label)
    PASSED += 1


def quiet(function, *args, **kwargs):
    with contextlib.redirect_stdout(io.StringIO()):
        return function(*args, **kwargs)


def test_local_day_and_day_label() -> None:
    saved = os.environ.get("TZ")
    os.environ["TZ"] = "America/Los_Angeles"
    time.tzset()
    try:
        check("a UTC morning lands on the prior Pacific date",
              boards._local_day("2026-08-03T05:00:00Z") == "2026-08-02")
        check("a UTC afternoon stays on that Pacific date",
              boards._local_day("2026-08-03T20:00:00.000000Z") == "2026-08-03")
    finally:
        if saved is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = saved
        time.tzset()
    check("a bad stamp keeps its first ten characters",
          boards._local_day("not-a-stamp") == "not-a-stam")
    check("an empty stamp is empty", boards._local_day("") == "")
    check("a day becomes day Mon year",
          boards._day_label("2026-08-02") == "2 Aug 2026")
    check("a bad day label is left as typed",
          boards._day_label("sometime") == "sometime")


def test_estimate_counts_thinking_tokens() -> None:
    versions = [{"key": "a", "label": "2 Aug 2026", "text": AUG},
                {"key": "t", "label": "Current", "text": NOW}]
    est = boards.estimate(versions, {"boards": {"model": boards.DEFAULT_MODEL}})
    paras = sum(1 for v in versions
                for p in boards.segment(v["text"], v["key"]) if not p.get("head"))
    check("paragraph count leaves headings out",
          est["paragraphs"] == paras == 4, est)
    check("output tokens are 60 per paragraph plus 4000 for thinking",
          est["output_tokens"] == 60 * paras + 4000, est)
    check("default effort stays low",
          boards.settings({})["effort"] == boards.DEFAULT_EFFORT == "low")


def test_counts_after_a_match() -> None:
    versions = [{"key": "a", "label": "Aug", "text": AUG},
                {"key": "t", "label": "Now", "text": NOW}]
    topics = {"topics": [{"id": "T1", "label": "House"}],
              "paras": {"a.1": ["T1"], "t.1": ["T1"]}}
    none = boards._counts(versions, topics, set())
    one = boards._counts(versions, topics, {"t.1"})
    # After a match: green/blue count; plain (unmatched t.2, image tag) do not.
    check("Not-done totals only coloured paragraphs",
          none == {"total": 2, "handled": 0}, none)
    check("a tick on a coloured paragraph raises handled",
          one == {"total": 2, "handled": 1}, one)
    before = boards._counts(versions, {}, set())
    check("before a match every non-tag paragraph counts",
          before["total"] == 3 and before["handled"] == 0, before)


def test_rename_carries_the_board_and_keeps_frozen_names() -> None:
    check("boards.file is in the rename carry list",
          ("boards", "file") in docs.NAME_COLUMNS)
    with tempfile.TemporaryDirectory() as tmp:
        ws = Path(tmp) / "ws"
        (ws / ".authorlm").mkdir(parents=True)
        ms = ws / "book"
        ms.mkdir()
        (ms / "toc.toml").write_text('[[chapter]]\nfile = "ethics.md"\n',
                                     encoding="utf-8")
        (ms / "ethics.md").write_text(NOW, encoding="utf-8")
        db = Database(ws / ".authorlm" / "authorlm.db")
        manuscript = dict(api.register_manuscript(db, "book", str(ms)))
        # One past day so create can freeze a past text under morals.md.
        from authorlm import revisions
        row = revisions.record_version(
            db, manuscript["id"],
            {"toc.toml": '[[chapter]]\nfile = "morals.md"\n',
             "morals.md": AUG}, None)
        db.conn.execute(
            "UPDATE manuscript_versions SET created_at = ? WHERE id = ?",
            ("2026-08-02T18:00:00.000000Z", row["id"]))
        db.conn.commit()
        board_id = boards.create(
            db, manuscript, "ethics.md",
            [{"as_of": "2026-08-02", "file": "morals.md"}])["id"]
        before = json.loads(db.one(
            "SELECT versions FROM boards WHERE id = ?", (board_id,))["versions"])
        quiet(api.rename_document, db, manuscript, {},
              "ethics.md", "virtue.md")
        row = dict(db.one("SELECT file, versions FROM boards WHERE id = ?",
                          (board_id,)))
        after = json.loads(row["versions"])
        check("the board's essay name follows the rename",
              row["file"] == "virtue.md", row["file"])
        check("frozen past and current file names inside the board stay",
              [v["file"] for v in before] == [v["file"] for v in after]
              and after[0]["file"] == "morals.md"
              and after[-1]["file"] == "ethics.md", after)


def main() -> int:
    print("local day and day label")
    test_local_day_and_day_label()
    print("estimate and settings")
    test_estimate_counts_thinking_tokens()
    print("Not-done counts")
    test_counts_after_a_match()
    print("rename carries boards.file")
    test_rename_carries_the_board_and_keeps_frozen_names()
    print(f"ALL CHECKS PASSED ({PASSED})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
