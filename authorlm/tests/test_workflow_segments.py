"""Unit pins for workflow_page._segments: stretch cuts at unit switches.

Construction and filters walk the essay in stretches cut whenever the
author changes the unit size (or construction mode). A stretch that
keeps the wrong prior unit, or that puts a turn on the wrong side of a
switch, walks the wrong text for every later unit (Q8). Page suites
exercise switches through the verbs; these pin the pure cut.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

os.environ["AUTHORLM_CONFIG"] = "/nonexistent/authorlm-test/config.toml"
os.environ["AUTHORLM_ENV"] = "/nonexistent/authorlm-test/.env"
os.environ["AUTHORLM_CLIENT"] = "none"

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from authorlm import workflow_page as wp  # noqa: E402

PASSED = 0


def check(label: str, cond: bool, detail: object = "") -> None:
    global PASSED
    print(f"  [{'ok' if cond else 'FAIL'}] {label}"
          + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        raise AssertionError(label)
    PASSED += 1


def turn(step: str, label: str, at: str) -> dict:
    return {"step": step, "unit_label": label, "created_at": at}


def switch(at: str, phase: str, **frm) -> dict:
    return {"kind": "unit-switch", "created_at": at,
            "detail": {"phase": phase, "from": dict(frm)}}


def test_no_switch_is_one_stretch() -> None:
    inst = {"unit": "paragraph", "filter_unit": "section",
            "construction_mode": "walk"}
    turns = [turn("construction", "p1", "t1"),
             turn("construction", "p2", "t2"),
             turn("filters", "s1", "t3")]
    got = wp._segments(turns, [], "construction", inst)
    check("no switch → one stretch with the instance's unit and mode",
          len(got) == 1
          and got[0][0] == {"unit": "paragraph", "mode": "walk"}
          and [t["unit_label"] for t in got[0][1]] == ["p1", "p2"], got)
    filt = wp._segments(turns, [], "filters", inst)
    check("filters ignore construction turns and use filter_unit",
          len(filt) == 1
          and filt[0][0] == {"unit": "section", "mode": "walk"}
          and [t["unit_label"] for t in filt[0][1]] == ["s1"], filt)


def test_unit_switch_cuts_and_replays_prior_unit() -> None:
    inst = {"unit": "paragraph", "filter_unit": "section",
            "construction_mode": "walk"}
    turns = [turn("construction", "s1", "2026-01-01T00:00:01"),
             turn("construction", "p1", "2026-01-01T00:00:03"),
             turn("construction", "p2", "2026-01-01T00:00:04")]
    decisions = [switch("2026-01-01T00:00:02", "construction",
                        unit="section")]
    got = wp._segments(turns, decisions, "construction", inst)
    check("two stretches: prior unit then current",
          len(got) == 2
          and got[0][0]["unit"] == "section"
          and got[1][0]["unit"] == "paragraph", got)
    check("turns land on the stretch their timestamp belongs to",
          [t["unit_label"] for t in got[0][1]] == ["s1"]
          and [t["unit_label"] for t in got[1][1]] == ["p1", "p2"], got)


def test_construction_mode_switch_and_foreign_ignored() -> None:
    inst = {"unit": "paragraph", "filter_unit": "section",
            "construction_mode": "beats"}
    turns = [turn("construction", "p1", "2026-01-01T00:00:01"),
             turn("construction", "b1:plan", "2026-01-01T00:00:03")]
    decisions = [
        switch("2026-01-01T00:00:02", "construction",
               construction_mode="walk"),
        # Wrong phase / kind must not cut.
        switch("2026-01-01T00:00:01.5", "filters", unit="paragraph"),
        {"kind": "other", "created_at": "2026-01-01T00:00:01.7",
         "detail": {"phase": "construction", "from": {"unit": "section"}}},
    ]
    got = wp._segments(turns, decisions, "construction", inst)
    check("a construction_mode switch cuts even without a unit change",
          len(got) == 2
          and got[0][0] == {"unit": "paragraph", "mode": "walk"}
          and got[1][0] == {"unit": "paragraph", "mode": "beats"}, got)
    check("foreign decisions do not invent stretches",
          [t["unit_label"] for t in got[0][1]] == ["p1"]
          and [t["unit_label"] for t in got[1][1]] == ["b1:plan"], got)

    # Filters: construction_mode in from is ignored; only filter_unit cuts.
    fdec = [switch("2026-01-01T00:00:02", "filters",
                   filter_unit="paragraph", construction_mode="beats")]
    fturns = [turn("filters", "p1", "2026-01-01T00:00:01"),
              turn("filters", "s1", "2026-01-01T00:00:03")]
    finst = {"unit": "paragraph", "filter_unit": "section",
             "construction_mode": "beats"}
    fgot = wp._segments(fturns, fdec, "filters", finst)
    check("filters cut on filter_unit and keep mode walk",
          len(fgot) == 2
          and fgot[0][0] == {"unit": "paragraph", "mode": "walk"}
          and fgot[1][0] == {"unit": "section", "mode": "walk"}, fgot)


def main() -> None:
    for name, fn in sorted((k, v) for k, v in globals().items()
                           if k.startswith("test_")):
        print(name)
        fn()
    print(f"{PASSED} checks passed")


if __name__ == "__main__":
    main()
