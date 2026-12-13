"""`gdocs.unpaired_forms`: a form and its open record are one thing (#639).

Doctor and withdraw both trust this pairing. A replace must match on its
old half (byte for byte); an insert has no old half and pairs by count.
Wrong pairing would leave a form in the tab with no record, or a record
with no form, after a withdraw or a failed stage — the half-left-alone
bug #639 closed. Hermetic: a scratch database and marked markdown, no Doc.
Run: python3 tests/test_unpaired_forms.py
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from authorlm import gdocs
from authorlm.db import Database, ko_fields

PASSED = 0


def check(label: str, cond: bool, detail: object = "") -> None:
    global PASSED
    print(f"  [{'ok' if cond else 'FAIL'}] {label}"
          + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        raise AssertionError(label)
    PASSED += 1


def _thread(db: Database, mid: str, file: str, *, old: str, new: str,
            state: str = "written", origin: str = "o") -> dict:
    row = {
        **ko_fields("dt"),
        "manuscript_id": mid,
        "origin_type": "filter",
        "origin_id": origin,
        "file": file,
        "proposed_old": old,
        "proposed_new": new,
        "state": state,
        "our_reply_ids": "[]",
        "metadata": json.dumps({}),
    }
    db.insert("doc_threads", row)
    return row


def test_replace_and_insert_pairing() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        db = Database(Path(tmp) / "authorlm.db")
        mid, file = "m-1", "essay.md"
        a = _thread(db, mid, file, old="Alpha.", new="Alpha, fixed.",
                    origin="r1")
        b = _thread(db, mid, file, old="", new="An insert.", origin="i1")
        marked = ("Lead.\n\n<<Alpha.>>{{Alpha, fixed.}}\n\n"
                  "{{An insert.}}\n\nTail.\n")
        lone = gdocs.unpaired_forms(db, {"id": mid}, file, marked)
        check("a matched replace and insert leave nothing unpaired",
              lone == {"forms": [], "records": []}, lone)

        # Form in the tab with no record: old half rewritten, so pairing
        # fails on the replace.
        lone = gdocs.unpaired_forms(
            db, {"id": mid}, file,
            "Lead.\n\n<<Alpha, rewritten.>>{{Alpha, fixed.}}\n\n"
            "{{An insert.}}\n")
        check("a replace whose old half no longer matches is a lone form, "
              "and its record is left unpaired",
              len(lone["forms"]) == 1 and lone["forms"][0]["kind"] == "replace"
              and [r["id"] for r in lone["records"]] == [a["id"]],
              lone)

        # Record with no form: drop the insert from the tab.
        lone = gdocs.unpaired_forms(
            db, {"id": mid}, file,
            "Lead.\n\n<<Alpha.>>{{Alpha, fixed.}}\n\nTail.\n")
        check("an open insert record with no {{new}} in the tab is unpaired",
              lone["forms"] == []
              and [r["id"] for r in lone["records"]] == [b["id"]],
              lone)


def test_inserts_pair_in_order_and_settled_rows_are_ignored() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        db = Database(Path(tmp) / "authorlm.db")
        mid, file = "m-2", "essay.md"
        first = _thread(db, mid, file, old="", new="First.", origin="i1")
        second = _thread(db, mid, file, old="", new="Second.", origin="i2")
        _thread(db, mid, file, old="Old.", new="Settled.",
                state="applied", origin="done")
        # Two inserts in the tab, first with first — even if the author
        # reworded the new halves (inserts do not pair on text).
        marked = "A.\n\n{{First, reworded.}}\n\n{{Second, also.}}\n"
        lone = gdocs.unpaired_forms(db, {"id": mid}, file, marked)
        check("inserts pair by count in order; reworded new halves still match",
              lone == {"forms": [], "records": []}, lone)
        # One insert left in the tab: the first record takes it, the
        # second is unpaired; applied rows never enter the check.
        lone = gdocs.unpaired_forms(db, {"id": mid}, file, "A.\n\n{{Only.}}\n")
        check("extra insert records are unpaired; applied ones are ignored",
              lone["forms"] == []
              and [r["id"] for r in lone["records"]] == [second["id"]]
              and first["id"] not in [r["id"] for r in lone["records"]],
              lone)
        check("a form with no open records is a lone form",
              gdocs.unpaired_forms(
                  db, {"id": mid}, "other.md",
                  "<<x>>{{y}}\n")["forms"][0]["kind"] == "replace")


def main() -> None:
    for name in sorted(n for n in globals() if n.startswith("test_")):
        print(name)
        globals()[name]()
    print(f"{PASSED} checks passed")


if __name__ == "__main__":
    main()
