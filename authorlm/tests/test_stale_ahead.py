"""`workflow_page._stale_ahead`: why a finished draft ahead must not be
adopted.

Adopting a draft after the walk moved, a filter/unit changed, a principle
landed, or the unit's text changed would record the wrong form as the
author's ruling. Hermetic: turns, decisions and the walk are stubbed.
Run: python3 tests/test_stale_ahead.py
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

from authorlm import workflow_page as wp  # noqa: E402
from authorlm.workflow import core  # noqa: E402

PASSED = 0


def check(label: str, cond: bool, detail: object = "") -> None:
    global PASSED
    print(f"  [{'ok' if cond else 'FAIL'}] {label}"
          + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        raise AssertionError(label)
    PASSED += 1


def _inst(**extra) -> dict:
    base = {"step": "filters", "filters": ["copyedit"], "filter_unit": "section",
            "unit": "paragraph", "construction_mode": "paragraph"}
    base.update(extra)
    return base


def _res(**extra) -> dict:
    base = {"step": "filters", "filters": ["copyedit"], "unit": "section",
            "decided": 0, "seq": 3, "label": "p2", "before": "Unit two."}
    base.update(extra)
    return base


def _fresh(inst=None, res=None, turns=None, decided=0, units=None):
    """Patch the doors `_stale_ahead` reads and call it."""
    inst = inst or _inst()
    res = res or _res()
    turns = turns if turns is not None else []
    units = units if units is not None else [
        {"label": "p2", "state": "open", "before": "Unit two."}]
    with mock.patch.object(wp, "_decided", return_value=decided), \
         mock.patch.object(core, "turns", return_value=turns), \
         mock.patch.object(wp, "_walk",
                           return_value={"units": units}):
        return wp._stale_ahead(None, {}, inst, res)


def test_stale_reasons() -> None:
    check("leaving the step that drafted it is stale",
          _fresh(inst=_inst(step="wrapup"))
          == "the instance left the filters step")

    check("a changed filter list is stale",
          _fresh(inst=_inst(filters=["copyedit", "clarity"]))
          == "the filters or the unit changed")

    check("a changed filter unit is stale",
          _fresh(inst=_inst(filter_unit="paragraph"),
                 res=_res(unit="section"))
          == "the filters or the unit changed")

    check("a new principle or ruling is stale",
          _fresh(decided=1, res=_res(decided=0))
          == "a principle or a ruling was recorded")

    check("a later redo of another unit came first",
          _fresh(turns=[{"seq": 4, "action": "redo", "unit_label": "p1",
                         "engine": "", "reason": ""}])
          == "the author's redo of p1 came first")

    check("a later reply came first",
          _fresh(turns=[{"seq": 5, "action": "reply", "unit_label": "p2",
                         "engine": "", "reason": ""}])
          == "the author's reply of p2 came first")

    check("a later engine edit came first",
          _fresh(turns=[{"seq": 4, "action": "edit", "unit_label": "p2",
                         "engine": "claude", "reason": ""}])
          == "the author's edit of p2 came first")

    check("a discuss that flags a principle unsettles and is stale",
          _fresh(turns=[{"seq": 4, "action": "discuss", "unit_label": "p1",
                         "engine": "", "reason": "this raises a principle",
                         "edits": {}}])
          == "the author's discuss of p1 came first")

    check("the unit no longer open is stale",
          _fresh(units=[{"label": "p2", "state": "pending",
                         "before": "Unit two."}])
          == "p2 is no longer open")

    check("a missing unit is stale",
          _fresh(units=[{"label": "p3", "state": "open", "before": "x"}])
          == "p2 is no longer open")

    check("changed unit text is stale",
          _fresh(units=[{"label": "p2", "state": "open",
                         "before": "Unit two, rewritten."}])
          == "p2's text changed")

    check("an unchanged walk adopts (None)",
          _fresh() is None)

    check("a plain author edit after the draft (no engine) does not stale",
          _fresh(turns=[{"seq": 4, "action": "edit", "unit_label": "p1",
                         "engine": "", "reason": ""}]) is None)

    check("a plain discuss question does not stale",
          _fresh(turns=[{"seq": 4, "action": "discuss", "unit_label": "p1",
                         "engine": "", "reason": "what does this mean?",
                         "edits": {}}]) is None)


def main() -> None:
    for name, fn in sorted((k, v) for k, v in globals().items()
                           if k.startswith("test_")):
        print(name)
        fn()
    print(f"{PASSED} checks passed")


if __name__ == "__main__":
    main()
