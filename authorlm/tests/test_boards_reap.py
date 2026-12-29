"""`boards._reap`: a match left `running` by a dead server is failed.

Leaving a zombie `running` row blocks a new match and hides that nothing
was stored. Hermetic: a scratch row + fake db; process liveness for a
foreign owner is stubbed. No network, no model.
Run: python3 tests/test_boards_reap.py
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from unittest import mock

os.environ["AUTHORLM_CONFIG"] = "/nonexistent/authorlm-test/config.toml"
os.environ["AUTHORLM_ENV"] = "/nonexistent/authorlm-test/.env"
os.environ["AUTHORLM_CLIENT"] = "none"

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from authorlm import boards  # noqa: E402

PASSED = 0


def check(label: str, cond: bool, detail: object = "") -> None:
    global PASSED
    print(f"  [{'ok' if cond else 'FAIL'}] {label}"
          + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        raise AssertionError(label)
    PASSED += 1


class FakeDb:
    def __init__(self) -> None:
        self.updates: list[tuple] = []

    def update(self, table, row_id, fields) -> None:
        self.updates.append((table, row_id, dict(fields)))


def test_reap_leaves_non_running_alone() -> None:
    db = FakeDb()
    row = {"id": "b1", "match_state": "done", "match_owner": boards.OWNER}
    boards._reap(db, row)
    check("a finished match is not rewritten",
          db.updates == [] and row["match_state"] == "done", db.updates)


def test_reap_keeps_live_owner_match() -> None:
    db = FakeDb()
    row = {"id": "live-1", "match_state": "running",
           "match_owner": boards.OWNER}
    with mock.patch.dict(boards._LIVE, {"live-1": object()}, clear=False):
        boards._reap(db, row)
    check("this process's live thread is left running",
          db.updates == [] and row["match_state"] == "running", db.updates)


def test_reap_fails_dead_owner_match() -> None:
    db = FakeDb()
    row = {"id": "dead-1", "match_state": "running",
           "match_owner": boards.OWNER, "match_error": ""}
    # Ensure it is not in _LIVE.
    boards._LIVE.pop("dead-1", None)
    boards._reap(db, row)
    check("a running match with no live thread is failed",
          row["match_state"] == "failed"
          and "interrupted" in row["match_error"]
          and db.updates
          and db.updates[0][0] == "boards"
          and db.updates[0][1] == "dead-1"
          and db.updates[0][2]["match_state"] == "failed",
          (row, db.updates))


def test_reap_foreign_owner_by_pid() -> None:
    db = FakeDb()
    row = {"id": "f1", "match_state": "running",
           "match_owner": "999999:abcd", "match_error": ""}
    with mock.patch.object(os, "kill", side_effect=ProcessLookupError):
        boards._reap(db, row)
    check("a dead foreign pid fails the match",
          row["match_state"] == "failed" and db.updates, (row, db.updates))

    db2 = FakeDb()
    row2 = {"id": "f2", "match_state": "running",
            "match_owner": "1:alive", "match_error": ""}
    with mock.patch.object(os, "kill", return_value=None):
        boards._reap(db2, row2)
    check("a live foreign pid leaves the match running",
          row2["match_state"] == "running" and db2.updates == [],
          (row2, db2.updates))

    db3 = FakeDb()
    row3 = {"id": "f3", "match_state": "running",
            "match_owner": "1:denied", "match_error": ""}
    with mock.patch.object(os, "kill", side_effect=PermissionError):
        boards._reap(db3, row3)
    check("PermissionError means the process lives; leave running",
          row3["match_state"] == "running" and db3.updates == [],
          (row3, db3.updates))

    db4 = FakeDb()
    row4 = {"id": "f4", "match_state": "running",
            "match_owner": "not-a-pid", "match_error": ""}
    boards._reap(db4, row4)
    check("a malformed owner is treated as gone and failed",
          row4["match_state"] == "failed" and db4.updates, (row4, db4.updates))


def main() -> None:
    for name, fn in sorted((k, v) for k, v in globals().items()
                           if k.startswith("test_")):
        print(name)
        fn()
    print(f"{PASSED} checks passed")


if __name__ == "__main__":
    main()
