"""The unit form edited in place (`web/audiobook/src/formMarks.ts`), run
under node.

These checks pin the editing rule and the round trip: the form opens as
the Doc's notation (`<<old>>{{new}}`); saving untouched gives the proposal
exactly; typed text is added; deleting a whole struck span, or Backspace
on its `>>`, keeps its words; typing inside `{{…}}` changes the addition;
Backspace on `}}` deletes a letter, not the bracket; Markdown (`*italic*`,
`**bold**`, headings, `[^RT3]` and its definition) survives character for
character, and the rendered HTML's text is exactly the marked text.
Hermetic: node with --experimental-strip-types; skipped when node is absent.
Run: python3 tests/test_form_marks.py
"""
from __future__ import annotations

import html
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "web" / "audiobook" / "src" / "formMarks.ts"
DIFF = SRC.with_name("wordDiff.ts")
PASSED = 0


def check(label: str, cond: bool, detail: object = "") -> None:
    global PASSED
    if not cond:
        print(f"  [FAIL] {label} — {detail}")
        raise AssertionError(label)
    PASSED += 1
    print(f"  [ok] {label}")


def call(fn: str, *args):
    script = (f"import * as fm from {json.dumps(str(SRC))};"
              f"import {{ diffWords }} from {json.dumps(str(DIFF))};"
              "const m={...fm,marked:(a,b)=>fm.toMarked(diffWords(a,b))};"
              "let d='';process.stdin.on('data',c=>d+=c).on('end',()=>{"
              "const [f,a]=JSON.parse(d);"
              "process.stdout.write(JSON.stringify(m[f](...a)));});")
    out = subprocess.run(
        ["node", "--experimental-strip-types", "--no-warnings",
         "--input-type=module", "-e", script],
        input=json.dumps([fn, list(args)]), capture_output=True, text=True,
        check=True)
    return json.loads(out.stdout)


def type_at(marked: str, caret: int, text: str) -> str:
    """What the browser leaves after typing `text` at `caret`, then the rule."""
    return call("applyEdit", marked, marked[:caret] + text + marked[caret:],
                caret + len(text))


def rendered_text(h: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", h))


def main() -> None:
    if not shutil.which("node"):
        print("skipped: node is not installed")
        return
    before = "The old man walked slowly home."
    after = "The old man ran home."

    print("test_opens_in_doc_notation")
    m = call("marked", before, after)
    check("the form reads as <<old>>{{new}}", m == "The old man <<walked slowly>>{{ran}} home.", m)
    check("saved untouched, it is the proposal", call("savedText", m) == after)
    check("a unit with no original is one addition",
          call("marked", "", "All new.") == "{{All new.}}")

    print("test_plain_edit")
    e = type_at(m, m.index(" home"), " quickly")
    check("typed outside a mark goes in as added text (merged into the "
          "addition it touches)", e["text"] == "The old man <<walked slowly>>{{ran quickly}} home.", e)
    check("and is saved", call("savedText", e["text"]) == "The old man ran quickly home.")
    e = type_at(m, 3, " very")
    check("typed in plain text away from a form, it becomes its own {{…}}",
          e["text"].startswith("The{{ very}} old"), e)
    check("the caret sits after what was typed, inside the braces",
          e["text"][:e["caret"]].endswith("very"), e)
    i = m.index("walked") + 3
    e = type_at(m, i, "X")
    check("typed inside a struck span lands after it", "<<walked slowly>>{{Xran}}" in e["text"], e)

    print("test_delete_struck_span")
    a = m.index("<<")
    b = m.index(">>") + 2
    e = call("applyEdit", m, m[:a] + m[b:])
    check("deleting a whole <<…>> keeps its words as plain text",
          e["text"] == "The old man walked slowly{{ran}} home.", e)
    e2 = call("backspace", m, b)
    check("Backspace on its >> does the same", e2["text"] == e["text"], e2)
    e3 = call("applyEdit", m, m[:b - 1] + m[b:])
    check("so does a browser-made one-letter delete of the bracket", e3["text"] == e["text"], e3)
    whole = m.index("{{ran}}") + len("{{ran}}")
    e4 = call("applyEdit", m, m[:a] + m[whole:])
    check("deleting a whole replacement keeps the original",
          call("savedText", e4["text"]) == before, e4)

    print("test_typing_inside_additions")
    i = m.index("ran") + 3
    e = type_at(m, i, "g")
    check("typing inside {{…}} changes the addition",
          call("savedText", e["text"]) == "The old man rang home.", e)
    close = m.index("}}") + 2
    e = call("backspace", m, close)
    check("Backspace on }} deletes the last letter, the brackets stay",
          e["text"] == "The old man <<walked slowly>>{{ra}} home.", e)
    one = "a {{x}} b"
    e = call("backspace", one, one.index("}}") + 2)
    check("an emptied addition goes, brackets and all", e["text"] == "a  b", e)
    e = call("applyEdit", m, m.replace("{{ran}}", ""))
    check("deleting a whole {{…}} drops it",
          call("savedText", e["text"]) == "The old man  home.", e)

    print("test_markdown_round_trip")
    md_before = ("# A heading\n\nHe said *so* and **more**.[^RT3]\n\n"
                 "[^RT3]: The note, with *emphasis*.")
    md_after = ("# A heading\n\nHe said *thus* and **more**.[^RT3]\n\n"
                "[^RT3]: The note, with *emphasis*, revised.")
    m = call("marked", md_before, md_after)
    check("saved untouched, Markdown is exact", call("savedText", m) == md_after, m)
    e = type_at(m, m.index("and **more**"), "again ")
    saved = call("savedText", e["text"])
    check("an edit keeps every asterisk and footnote marker",
          saved == md_after.replace("and **more**", "again and **more**"), saved)
    h = call("renderHtml", e["text"])
    check("the rendered text is exactly the marked text", rendered_text(h) == e["text"])
    check("italic, bold, heading, footnote anchor and definition are styled",
          all(x in h for x in ("<i>", "<b>", 'class="md-h"', 'class="md-fn"', 'class="md-fndef"')), h)
    check("Markdown characters are dimmed, never hidden",
          '<span class="md-mk">**</span>' in h and '<span class="md-mk"># </span>' in h, h)
    check("form brackets are dimmed", '<span class="fm-br">&lt;&lt;</span>' in h
          and '<span class="fm-br">{{</span>' in h, h)
    t = "ends with a line\n"
    check("a trailing newline renders a marker the reader skips",
          call("renderHtml", t).endswith("<br data-end>"))

    print("test_reserved")
    check("a text with its own {{ is flagged for the plain box",
          call("hasReserved", "set {{a},{b}}") is True)
    check("stray brackets are dropped on save", call("savedText", "a << b") == "a  b")
    print(f"{PASSED} checks passed")


if __name__ == "__main__":
    try:
        main()
    except AssertionError:
        sys.exit(1)
