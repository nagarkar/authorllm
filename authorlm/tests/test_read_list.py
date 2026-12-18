"""The audiobook page's reading list: chapters picked, ordered and read
through from start to finish.

Owner, 2026-12-17: "pick which chapters you want, and you just add them to
a list. You can reorder them ... And then you can hit read, and you can
basically go through each of them and read the whole thing from start to
finish." These checks pin the list itself (`web/audiobook/src/readList.ts`,
run under node with a fake browser): it is kept per manuscript in browser
storage and survives a reload, a chapter the book no longer has drops out,
the arrows reorder it, and the chapter after the last one is none. That the
page moves on to the next chapter is wired in `App.tsx` (`step`) and is
checked in the browser, not here.
Hermetic; skipped when node is absent.
Run: python3 tests/test_read_list.py
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "web" / "audiobook" / "src" / "readList.ts"
PASSED = 0

HARNESS = r"""
const store = new Map();
globalThis.localStorage = { getItem: k => store.has(k) ? store.get(k) : null,
  setItem: (k, v) => store.set(k, String(v)), removeItem: k => store.delete(k) };
const m = await import(SRC);
const out = {};
out.empty = m.loadList("SM");
let list = m.add(m.add(m.add([], "preface"), "sermons"), "end");
out.added = list;
out.addTwice = m.add(list, "sermons");
m.saveList("SM", list);
out.reloaded = m.loadList("SM");
out.otherBook = m.loadList("OTHER");
out.key = [...store.keys()];
out.known = m.loadList("SM", ["preface", "end"]);
out.up = m.move(list, 2, -1);
out.down = m.move(list, 0, 1);
out.topUp = m.move(list, 0, -1);
out.bottomDown = m.move(list, 2, 1);
out.removed = m.remove(list, "sermons");
out.after = [m.after(list, "preface"), m.after(list, "sermons"), m.after(list, "end"), m.after(list, "nowhere")];
out.readingOff = m.loadReading("SM");
m.saveReading("SM", true);
out.readingOn = m.loadReading("SM");
m.saveReading("SM", false);
out.readingOffAgain = m.loadReading("SM");
m.saveList("SM", []);
out.cleared = [...store.keys()];
store.set("authorlm.readList.SM", "not json");
out.broken = m.loadList("SM");
store.set("authorlm.readList.SM", JSON.stringify(["a", "a", 3, "", "b"]));
out.dirty = m.loadList("SM");
console.log(JSON.stringify(out));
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
        print("  skipped: node is not installed")
        return
    script = "const SRC = " + json.dumps(str(SRC)) + ";\n" + HARNESS
    r = subprocess.run(["node", "--experimental-strip-types", "--no-warnings",
                        "--input-type=module", "-e", script],
                       capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise AssertionError(r.stderr)
    o = json.loads(r.stdout)
    check("no list yet is an empty list", o["empty"] == [])
    check("chapters are added in the order chosen", o["added"] == ["preface", "sermons", "end"])
    check("a chapter is on the list once", o["addTwice"] == o["added"])
    check("the list survives a reload", o["reloaded"] == o["added"])
    check("each manuscript keeps its own list", o["otherBook"] == [] and o["key"] == ["authorlm.readList.SM"], o["key"])
    check("a chapter the book no longer has drops out", o["known"] == ["preface", "end"])
    check("the up arrow moves a chapter one place up", o["up"] == ["preface", "end", "sermons"])
    check("the down arrow moves a chapter one place down", o["down"] == ["sermons", "preface", "end"])
    check("the first cannot go up nor the last down", o["topUp"] == o["added"] and o["bottomDown"] == o["added"])
    check("a chapter is taken off", o["removed"] == ["preface", "end"])
    check("each chapter is followed by the next, the last and a stranger by none",
          o["after"] == ["sermons", "end", "", ""], o["after"])
    check("reading through is off, on, and off again, and survives a reload",
          (o["readingOff"], o["readingOn"], o["readingOffAgain"]) == (False, True, False))
    check("an emptied list leaves nothing in storage", o["cleared"] == [], o["cleared"])
    check("a broken saved list reads as empty", o["broken"] == [])
    check("repeats and non-names are dropped", o["dirty"] == ["a", "b"], o["dirty"])
    print(f"{PASSED} checks passed")


if __name__ == "__main__":
    main()
