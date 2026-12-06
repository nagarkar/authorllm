"""`workflow_page.check_elsewhere` (Also edit wrap-up items, #625).

An `elsewhere` item may be accepted only when its essay is on the Also
edit list and its quoted words still sit in that essay. Wrong gates would
land a change in an essay the author never listed, or accept a stale
quote that no longer matches the file.
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from authorlm import workflow_page as wp


def check(label: str, cond: bool, detail: object = "") -> None:
    status = "ok" if cond else "FAIL"
    print(f"  [{status}] {label}"
          + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        raise AssertionError(label)


def _item(**kw) -> dict:
    base = {"kind": "elsewhere", "state": "pending", "file": "other.md",
            "before": "Alpha stays as it is."}
    base.update(kw)
    return base


def test_check_elsewhere() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "other.md").write_text(
            "Alpha stays as it is.\n\nBeta waits.\n", encoding="utf-8")
        (root / "stranger.md").write_text("Gamma alone.\n", encoding="utf-8")
        manuscript = {"path": str(root)}
        inst = {"edit": ["other.md"], "file": "main.md"}

        ok = _item()
        wp.check_elsewhere(manuscript, inst, [ok])
        check("a listed essay with matching words stays applied",
              "unapplied" not in ok, ok)

        missing = _item(before="words that left the essay")
        wp.check_elsewhere(manuscript, inst, [missing])
        check("missing words are unapplied with the file named",
              "unapplied" in missing
              and "not in other.md" in missing["unapplied"],
              missing)

        unlisted = _item(file="stranger.md", before="Gamma alone.")
        wp.check_elsewhere(manuscript, inst, [unlisted])
        check("an essay off the Also edit list cannot be accepted",
              "Also edit list" in (unlisted.get("unapplied") or ""),
              unlisted)

        blank = _item(file="", before="Alpha stays as it is.")
        wp.check_elsewhere(manuscript, inst, [blank])
        check("an empty file field is treated as not on the list",
              "Also edit list" in (blank.get("unapplied") or ""),
              blank)

        settled = _item(state="accepted")
        wp.check_elsewhere(manuscript, inst, [settled])
        check("already accepted items are left alone",
              "unapplied" not in settled, settled)

        other_kind = {"kind": "terms", "state": "pending", "file": "other.md",
                      "before": "nope"}
        wp.check_elsewhere(manuscript, inst, [other_kind])
        check("non-elsewhere kinds are ignored",
              "unapplied" not in other_kind, other_kind)

        # One pass loads the essay map once; a second call with a patched
        # reader would still see the same files if caching broke — pin that
        # the listed match still clears after an unlisted neighbour.
        again = _item()
        wp.check_elsewhere(manuscript, inst, [unlisted, again])
        check("a good item after a bad neighbour is still applied",
              "unapplied" not in again, again)


def test_check_elsewhere_loads_files_lazily() -> None:
    """When every item is already settled or not elsewhere, the essay map
    is never read (no disk walk for a wrap-up with nothing to gate)."""
    items = [_item(state="edited"),
             {"kind": "removed", "state": "pending", "file": "x",
              "before": "y"}]
    with mock.patch.object(wp.core, "_files", side_effect=AssertionError(
            "should not load essays")):
        wp.check_elsewhere({"path": "/nope"}, {"edit": ["other.md"]}, items)
    check("settled/non-elsewhere items skip the essay map", True)


def main() -> None:
    for t in (test_check_elsewhere, test_check_elsewhere_loads_files_lazily):
        print(f"{t.__name__}:")
        t()
    print("ALL CHECKS PASSED")


if __name__ == "__main__":
    main()
