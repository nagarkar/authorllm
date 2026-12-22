"""`workflow.landing._files_of` (Also edit landings, #625).

Land writes the instance essay first, then each Also-edit essay a ruling
touches, once each, in first-seen order. A wrong order would push the
wrong Doc tab first or re-land the same file twice when two elsewhere
items share an essay.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from authorlm.workflow.landing import _files_of


def check(label: str, cond: bool, detail: object = "") -> None:
    status = "ok" if cond else "FAIL"
    print(f"  [{status}] {label}"
          + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        raise AssertionError(label)


def test_files_of() -> None:
    inst = {"file": "main.md"}
    check("only the instance essay when nothing else is ruled",
          _files_of(inst, [{"file": "main.md"}, {"file": "main.md"}])
          == ["main.md"])
    check("instance essay first, then each other file once, first-seen",
          _files_of(inst, [
              {"file": "main.md"},
              {"file": "other.md"},
              {"file": "third.md"},
              {"file": "other.md"},
              {"file": "main.md"},
          ]) == ["main.md", "other.md", "third.md"])
    check("elsewhere-only units still put the instance essay first",
          _files_of(inst, [{"file": "other.md"}, {"file": "third.md"}])
          == ["main.md", "other.md", "third.md"])
    check("empty units still land the instance essay alone",
          _files_of(inst, []) == ["main.md"])


def main() -> None:
    print("test_files_of:")
    test_files_of()
    print("ALL CHECKS PASSED")


if __name__ == "__main__":
    main()
