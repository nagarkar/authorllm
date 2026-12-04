"""Phone typing (`web/audiobook/src/typingFocus.ts`), run under node with a
fake browser.

These checks pin: a scroll that folds the browser's toolbar (a small
resize of the visual viewport) does not make the box refit and scroll
again, so the page cannot shake up and down (owner, 2026-11-28); the
keyboard opening (a large resize) still refits the box.
Hermetic: node with --experimental-strip-types; skipped when node is absent.
Run: python3 tests/test_typing_focus.py
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "web" / "audiobook" / "src" / "typingFocus.ts"
PASSED = 0

HARNESS = r"""
const doc = {}; const vvL = []; let scrolls = 0; let toolbarOpen = true; let base = 600;
class HTMLTextAreaElement { constructor() { this.style = {}; }
  getBoundingClientRect() { return { top: 300 }; } }
globalThis.HTMLTextAreaElement = HTMLTextAreaElement;
const vv = { height: 600, offsetTop: 0,
  addEventListener: (k, f) => vvL.push(f) };
globalThis.window = { visualViewport: vv, innerHeight: 600,
  matchMedia: () => ({ matches: true }),
  setTimeout: (f) => { f(); return 1; }, clearTimeout: () => {},
  scrollBy: () => { scrolls++; if (scrolls > 200) return;
    // A scroll folds or unfolds the toolbar: the visual viewport changes
    // by a toolbar's height and fires resize.
    toolbarOpen = !toolbarOpen; vv.height = toolbarOpen ? base : base - 60;
    for (const f of vvL) f(); } };
globalThis.document = { documentElement: { classList: { add() {}, remove() {} } },
  activeElement: null,
  addEventListener: (k, f) => { doc[k] = f; } };
const { installTypingFocus } = await import(SRC);
installTypingFocus();
const box = new HTMLTextAreaElement();
doc.focusin({ target: box });
const afterFocus = scrolls;
// The keyboard opens: a large resize.
base = 300; vv.height = 300; for (const f of vvL) f();
const afterKeyboard = scrolls;
process.stdout.write(JSON.stringify({ afterFocus, afterKeyboard, height: box.style.height }));
"""


def check(label: str, cond: bool, detail: object = "") -> None:
    global PASSED
    if not cond:
        print(f"  [FAIL] {label} — {detail}")
        raise AssertionError(label)
    PASSED += 1
    print(f"  [ok] {label}")


def main() -> None:
    if not shutil.which("node"):
        print("skipped: node is not installed")
        return
    script = "const SRC = " + json.dumps(str(SRC)) + ";\n" + HARNESS
    out = subprocess.run(["node", "--experimental-strip-types", "--no-warnings",
                          "--input-type=module", "-e", script],
                         capture_output=True, text=True, check=True)
    r = json.loads(out.stdout)
    print("test_no_shaking")
    check("focusing a box scrolls a bounded number of times, not in a loop "
          "with the toolbar", r["afterFocus"] <= 4, r)
    check("the keyboard opening still refits the box",
          r["afterKeyboard"] > r["afterFocus"] and r["afterKeyboard"] <= r["afterFocus"] + 2 and r["height"] == "156px", r)
    css = (SRC.parent / "styles.css").read_text()
    check("while typing, pinned bars scroll with the page and the player hides",
          "html.typing .bar.confirm,html.typing .lint-legacy.bar.confirm{position:static}" in css
          and "html.typing footer.player" in css)
    print(f"{PASSED} checks passed")


if __name__ == "__main__":
    try:
        main()
    except AssertionError:
        sys.exit(1)
