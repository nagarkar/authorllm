"""Direct pins for comic layout renumbering and hide gates (#729/#735).

`renumber_layout` moves a balloon's box onto sfx (or back) and drops tip
fields that do not apply; `set_hidden` refuses an empty key so a layout
file is never written under a blank panel name. Balloon CUJ coverage is
in `test_comic.py`; these are the pure layout edges.

Hermetic: a scratch layout JSON, no network, no model.
Run: python3 tests/test_comic_layout_kind.py
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from authorlm import comic

PASSED = 0


def check(label: str, cond: bool, detail: object = "") -> None:
    global PASSED
    print(f"  [{'ok' if cond else 'FAIL'}] {label}"
          + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        raise AssertionError(label)
    PASSED += 1


def main() -> None:
    root = Path(tempfile.mkdtemp(prefix="comic-layout-"))
    stem, key = "strip-1", "panel-a"

    print("balloon to sfx drops tip fields; line removal shifts later boxes")
    comic.save_layout(root, stem, {"panels": {key: {
        "balloons": [
            {"n": 0, "x": 0.1, "y": 0.2, "w": 0.3, "h": 0.15,
             "tx": 1, "ty": 2, "rot": 3},
            {"n": 1, "x": 0.5, "y": 0.6, "w": 0.2, "h": 0.1},
        ],
        "sfx": [],
    }}})
    comic.renumber_layout(root, stem, key, kind_from="speech", kind_to="sfx", n=0)
    panel = comic.load_layout(root, stem)["panels"][key]
    check("the balloon box moved to sfx without tip fields",
          panel["balloons"] == [{"n": 1, "x": 0.5, "y": 0.6, "w": 0.2, "h": 0.1}]
          and panel["sfx"] == [{"n": 0, "x": 0.1, "y": 0.2, "w": 0.3, "h": 0.15}],
          panel)
    taken = comic.renumber_layout(root, stem, key, removed=0)
    panel = comic.load_layout(root, stem)["panels"][key]
    check("removing a line returns its box and renumbers later ones",
          taken == {"sfx": {"n": 0, "x": 0.1, "y": 0.2, "w": 0.3, "h": 0.15}}
          and panel["sfx"] == []
          and panel["balloons"] == [{"n": 0, "x": 0.5, "y": 0.6, "w": 0.2, "h": 0.1}],
          (taken, panel))
    comic.renumber_layout(root, stem, key, inserted=0, boxes=taken)
    panel = comic.load_layout(root, stem)["panels"][key]
    check("insert puts the removed box back and shifts later lines down",
          panel["sfx"] == [{"n": 0, "x": 0.1, "y": 0.2, "w": 0.3, "h": 0.15}]
          and panel["balloons"] == [{"n": 1, "x": 0.5, "y": 0.6, "w": 0.2, "h": 0.1}],
          panel)

    print("hide refuses an empty key; save_layout keeps hidden")
    try:
        comic.set_hidden(root, stem, "", True)
        check("empty key raises", False)
    except ValueError as err:
        check("empty key raises", "hidden by its key" in str(err), err)
    comic.set_hidden(root, stem, key, True)
    comic.save_layout(root, stem, {"panels": {key: {"balloons": [], "sfx": []}}})
    check("saving boxes alone leaves the hidden list as it was",
          comic.hidden_keys(root, stem) == {key},
          comic.load_layout(root, stem))

    print(f"{PASSED} checks passed")


if __name__ == "__main__":
    try:
        main()
    except AssertionError:
        sys.exit(1)
