"""`workflow.context.essay_label` (Also edit list, #625).

Whole essays carry a fixed wording of their roles so the engine knows
what may bind, what is voice-only, and what may also be changed. A wrong
label would invite edits to a reference essay or hide that an Also-edit
essay is fair game for wrap-up `elsewhere` items.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from authorlm.workflow.context import essay_label


def check(label: str, cond: bool, detail: object = "") -> None:
    status = "ok" if cond else "FAIL"
    print(f"  [{status}] {label}"
          + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        raise AssertionError(label)


def test_essay_label() -> None:
    check("reference alone", essay_label(["reference"]) == "reference")
    check("voice alone", essay_label(["voice"]) == "voice")
    check("reference and voice join with and",
          essay_label(["reference", "voice"]) == "reference and voice")
    check("aware alone has no binding words, only the aware tag",
          essay_label(["aware"]) == ", also aware")
    check("edit alone is may be changed",
          essay_label(["edit"]) == "may be changed")
    check("reference plus edit",
          essay_label(["reference", "edit"])
          == "reference, may be changed")
    check("reference, voice, aware, and edit keep fixed order and tags",
          essay_label(["edit", "aware", "voice", "reference"])
          == "reference and voice, also aware, may be changed")
    check("aware after voice",
          essay_label(["voice", "aware"]) == "voice, also aware")
    check("empty roles yield an empty label", essay_label([]) == "")
    check("sources alone is not a whole-essay role label",
          essay_label(["sources"]) == "")


def main() -> None:
    print("test_essay_label:")
    test_essay_label()
    print("ALL CHECKS PASSED")


if __name__ == "__main__":
    main()
