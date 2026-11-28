"""The page's word diff (`web/audiobook/src/wordDiff.ts`), run under node.

These checks pin: a section-sized form (two sentences changed in ~900
words a side) shows only the changed words, never the whole section
deleted and re-added; the pieces put back together give the old and the
new text exactly; a change spread over many paragraphs still diffs by
paragraph; a small diff is word by word as before.
Hermetic: node with --experimental-strip-types; skipped when node is absent.
Run: python3 tests/test_word_diff.py
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "web" / "audiobook" / "src" / "wordDiff.ts"
PASSED = 0


def check(label: str, cond: bool, detail: object = "") -> None:
    global PASSED
    if not cond:
        print(f"  [FAIL] {label} — {detail}")
        raise AssertionError(label)
    PASSED += 1
    print(f"  [ok] {label}")


def diff(a: str, b: str) -> list:
    script = (f"import {{ diffWords }} from {json.dumps(str(SRC))};"
              "let d='';process.stdin.on('data',c=>d+=c).on('end',()=>{"
              "const [a,b]=JSON.parse(d);"
              "process.stdout.write(JSON.stringify(diffWords(a,b)));});")
    out = subprocess.run(
        ["node", "--experimental-strip-types", "--no-warnings",
         "--input-type=module", "-e", script],
        input=json.dumps([a, b]), capture_output=True, text=True, check=True)
    return json.loads(out.stdout)


def joined(pieces: list, keep: int) -> str:
    return "".join(s for op, s in pieces if op in (0, keep))


def section(n: int, tag: str = "") -> str:
    paras = [" ".join(f"word{p}x{w}" for w in range(45)) + "." for p in range(n)]
    return "\n\n".join(paras) + tag


def main() -> None:
    if not shutil.which("node"):
        print("skipped: node is not installed")
        return
    print("test_section_sized_form")
    a = section(20)
    b = a.replace("word3x5 word3x6", "a changed phrase", 1).replace(
        "word17x40.", "word17x40, with an ending.", 1)
    p = diff(a, b)
    removed = joined([x for x in p if x[0] == -1], -1)
    check("a ~900-word section with two edits is a real diff, not a "
          "wholesale replace", len(removed) < 40, removed[:200])
    check("the pieces give the old text back", joined(p, -1) == a)
    check("and the new text", joined(p, 1) == b)

    print("test_many_paragraphs_changed")
    a = section(60)
    b = "\n\n".join(x + (" Added." if i % 3 == 0 else "")
                    for i, x in enumerate(a.split("\n\n")))
    p = diff(a, b)
    added = joined([x for x in p if x[0] == 1], 1)
    check("changes spread over many paragraphs still show only what changed",
          added.count("Added.") == 20 and len(added) < 400, added[:200])
    check("old and new texts are kept exactly",
          joined(p, -1) == a and joined(p, 1) == b)

    print("test_small_diff")
    p = diff("the revaluation of values is hard", "the revaluation of all values")
    check("a small diff is word by word",
          [-1, " is hard"] in p or any(op == 1 and "all" in s for op, s in p), p)
    check("and reassembles", joined(p, -1) == "the revaluation of values is hard"
          and joined(p, 1) == "the revaluation of all values")
    print(f"{PASSED} checks passed")


if __name__ == "__main__":
    try:
        main()
    except AssertionError:
        sys.exit(1)
