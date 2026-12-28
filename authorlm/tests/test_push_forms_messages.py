"""`audiobook._forms_message` / `_changes`: Push and save hold messages
name how many forms wait and what to press (undecided vs ruled vs
foreign).

The 2026-12-27 incident: every form ruled and Push seeming to do nothing
— the message must say the ruled changes will merge on Push, not that
there are "no forms to merge". Pure helpers; no session, no Google.
Run: python3 tests/test_push_forms_messages.py
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

os.environ.setdefault("AUTHORLM_CONFIG", "/nonexistent/authorlm-test/config.toml")
os.environ.setdefault("AUTHORLM_ENV", "/nonexistent/authorlm-test/.env")
os.environ.setdefault("AUTHORLM_CLIENT", "none")

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from authorlm.audiobook import _changes, _forms_message

PASSED = 0


def check(label: str, cond: bool, detail: object = "") -> None:
    global PASSED
    status = "ok" if cond else "FAIL"
    print(f"  [{status}] {label}"
          + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        raise AssertionError(label)
    PASSED += 1


def test_changes_plural() -> None:
    check("one is singular", _changes(1) == "1 change")
    check("zero is plural", _changes(0) == "0 changes")
    check("many is plural", _changes(3) == "3 changes")


def test_undecided_outranks_ruled() -> None:
    wait = {"ruled": 2, "undecided": 1, "others": 0}
    msg = _forms_message("ch.md", wait)
    check("undecided names the count and Merge forms",
          "1 change you have not decided on" in msg
          and "Merge forms page" in msg and "press Push" in msg, msg)
    check("undecided does not claim a merge-on-Push",
          "will merge when you press Push" not in msg, msg)


def test_others_when_no_undecided() -> None:
    wait = {"ruled": 1, "undecided": 0, "others": 2}
    msg = _forms_message("ch.md", wait)
    check("foreign forms say the page does not rule them",
          "does not rule" in msg and "Settle them first" in msg, msg)


def test_ruled_ready_to_merge() -> None:
    wait = {"ruled": 2, "undecided": 0, "others": 0}
    msg = _forms_message("ch.md", wait)
    check("ruled-only says they will merge on Push",
          "2 changes you decided on will merge when you press Push" in msg,
          msg)
    check("ruled-only uses 'did not push … yet'",
          msg.startswith("did not push ch.md yet:"), msg)
    one = _forms_message("a.md", {"ruled": 1, "undecided": 0, "others": 0})
    check("one ruled change stays singular",
          "1 change you decided on will merge" in one, one)


def main() -> None:
    test_changes_plural()
    test_undecided_outranks_ruled()
    test_others_when_no_undecided()
    test_ruled_ready_to_merge()
    print(f"test_push_forms_messages: {PASSED} checks passed")


if __name__ == "__main__":
    main()
