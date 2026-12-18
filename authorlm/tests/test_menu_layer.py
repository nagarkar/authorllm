"""The menu of views on a phone (`web/audiobook/src/styles.css`).

Pins: while the menu is open its header sits above the player bar, so the
menu's last entries (Audition, Files) are not hidden behind the bar (the
owner could not reach Files on a phone, 2026-12-18).
Hermetic: reads the stylesheet. Run: python3 tests/test_menu_layer.py
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

CSS = Path(__file__).resolve().parents[1] / "web" / "audiobook" / "src" / "styles.css"
PASSED = 0


def check(name: str, ok: bool, detail: object = "") -> None:
    global PASSED
    print(f"  [{'ok' if ok else 'FAIL'}] {name}" + ("" if ok else f"  {detail}"))
    assert ok
    PASSED += 1


def layer(css: str, selector: str) -> int:
    m = re.search(re.escape(selector) + r"\{[^}]*z-index:(\d+)", css)
    return int(m.group(1)) if m else -1


def main() -> None:
    css = CSS.read_text(encoding="utf-8")
    print("test_menu_above_player")
    player = layer(css, "footer.player")
    check("the player bar has a layer", player > 0, player)
    check("the header with the menu open is above the player bar",
          layer(css, "header:has(.sheet-backdrop)") > player,
          (layer(css, "header:has(.sheet-backdrop)"), player))
    print(f"{PASSED} checks passed")


if __name__ == "__main__":
    try:
        main()
    except AssertionError:
        sys.exit(1)
