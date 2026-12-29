"""`workflow_page._after_wrapup`: place accepted wrap-up items into the
construction text, or name them unplaced.

Wrong answers would drop an accepted term/placeholder from the working
text, invent a home for a removed passage that is no longer in the essay,
or leave triple blank lines after a cut. Hermetic: the construction walk
and wrap-up inventory are stubbed; no database, no Doc, no model.
Run: python3 tests/test_after_wrapup.py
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

PASSED = 0


def check(label: str, cond: bool, detail: object = "") -> None:
    global PASSED
    print(f"  [{'ok' if cond else 'FAIL'}] {label}"
          + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        raise AssertionError(label)
    PASSED += 1


def _item(kind: str, before: str, *, state: str = "accepted",
          text: str = "", label: str | None = None) -> dict:
    return {"label": label or f"w:{kind}:1", "kind": kind, "before": before,
            "state": state, "text": text}


def test_places_accepted_and_skips_the_rest() -> None:
    construction = ("Lead.\n\nOLD TERM\n\n"
                    "A placeholder here.\n\n"
                    "Keep this paragraph.\n\n\n\n"
                    "Tail.")
    items = [
        _item("terms", "OLD TERM", text="New term"),
        _item("placeholders", "A placeholder here.", text="Filled in."),
        _item("removed", "Keep this paragraph.", state="pending",
              text=""),  # not yet ruled
        _item("elsewhere", "elsewhere words", text="other essay"),
        _item("removed", "already gone", state="accepted", text=""),
    ]

    with mock.patch.object(wp, "_phase_walk",
                           return_value={"text": construction}), \
         mock.patch.object(wp, "_wrapup",
                           return_value={"items": items}):
        out = wp._after_wrapup(None, {}, {}, turns=[])

    check("an accepted term is replaced once where it stood",
          "New term" in out["text"] and "OLD TERM" not in out["text"],
          out["text"])
    check("an accepted placeholder is replaced once",
          "Filled in." in out["text"]
          and "A placeholder here." not in out["text"], out["text"])
    check("a pending item is left alone",
          "Keep this paragraph." in out["text"], out["text"])
    check("an elsewhere item is never placed into this essay",
          "other essay" not in out["text"], out["text"])
    check("a missing accepted before is listed unplaced, never guessed",
          out["unplaced"] == [{"label": "w:removed:1", "kind": "removed",
                               "text": ""}],
          out["unplaced"])
    check("runs of blank lines collapse to one blank line",
          "\n\n\n" not in out["text"]
          and "Keep this paragraph.\n\nTail." in out["text"],
          out["text"])


def test_edited_replacement_and_empty_cut() -> None:
    with mock.patch.object(wp, "_phase_walk",
                           return_value={"text": "Alpha. Cut me. Beta."}), \
         mock.patch.object(wp, "_wrapup", return_value={"items": [
             _item("removed", "Cut me.", state="edited", text=""),
         ]}):
        out = wp._after_wrapup(None, {}, {}, turns=[])
    check("an edited cut removes its before text",
          out["text"] == "Alpha.  Beta." and not out["unplaced"], out)


def main() -> None:
    for name, fn in sorted((k, v) for k, v in globals().items()
                           if k.startswith("test_")):
        print(name)
        fn()
    print(f"{PASSED} checks passed")


if __name__ == "__main__":
    main()
