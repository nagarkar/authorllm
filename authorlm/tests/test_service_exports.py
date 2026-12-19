"""`export graphics` and `export proofread` (`authorlm/service_exports.py`):
what a designer and a proofreader are handed.

Graphics: one zip with the cover and each picture the selection prints,
at its stored size, numbered in reading order, and a contents page with
each picture's place, size and description; a part of the book packages
only that part's pictures. Proofread: a Word copy in the proofreading
format unless a flag says otherwise, under its own name so a plain Word
export is left as it was, and a style sheet that carries the author's
notes and what the text shows.

Hermetic: a scratch workspace, pandoc locally, no network, no model.
Run: python3 tests/test_service_exports.py
"""
from __future__ import annotations

import re
import shutil
import sys
import tempfile
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

import test_passes  # noqa: E402,F401  (pins config/.env away from the real ones)

from test_export_docx_format import check, run  # noqa: E402

ONE = ("# Sermon One\n\n[Illustration: A clay lamp… ⇢ a-lamp.md | caption: The lamp | cast: the-keeper]\n"
       "![](_illustrations/a-lamp-0000-0000-01.png)\n\n"
       "The Dead came to Jerusalem, and the dead of old were with them. "
       "They asked for bread, water, and salt. Naught was given, lest they "
       "stay. The smoke would rise. It was a well-worn road.\n")
TWO = ("# Sermon Two\n\n[Illustration: A stone gate… ⇢ a-gate.md | cast: the-keeper]\n"
       "![](_illustrations/a-gate-0000-0000-02.png)\n\nSecond, said Jung.\n")
FILES = {"title.md": "# **The Whole Book**\n", "one.md": ONE, "two.md": TWO}
TOC = "".join(f'[[chapter]]\nfile = "{name}"\n\n' for name in FILES)


def body(docx: Path) -> str:
    with zipfile.ZipFile(docx) as z:
        return z.read("word/document.xml").decode("utf-8")


def styles(docx: Path) -> str:
    with zipfile.ZipFile(docx) as z:
        return z.read("word/styles.xml").decode("utf-8")


def main() -> int:
    if shutil.which("pandoc") is None:
        print("SKIP: pandoc not installed")
        return 0
    from PIL import Image
    tmp = Path(tempfile.mkdtemp())
    try:
        ws, ms = tmp / "ws", tmp / "ws" / "Book"
        ms.mkdir(parents=True)
        for name, text in FILES.items():
            (ms / name).write_text(text, encoding="utf-8")
        (ms / "toc.toml").write_text(TOC, encoding="utf-8")
        plates = ms / "_illustrations"
        (plates / "prompts").mkdir(parents=True)
        Image.new("RGB", (300, 200), "white").save(plates / "a-lamp-0000-0000-01.png")
        Image.new("RGB", (120, 90), "white").save(plates / "a-gate-0000-0000-02.png")
        (plates / "prompts" / "a-lamp.md").write_text(
            "A clay lamp in a tall niche, drawn in ink.\n", encoding="utf-8")
        (plates / "prompts" / "a-gate.md").write_text(
            "A stone gate at dusk.\n", encoding="utf-8")
        (ms / "_assets").mkdir()
        Image.new("RGB", (160, 240), "black").save(ms / "_assets" / "cover.jpg")
        w = ["--workspace", str(ws)]
        run(w + ["init", "--name", "Book", "--path", str(ms), "--extraction", "off"])
        run(w + ["manuscript", "set", "--author", "Ada Q. Writer",
                 "--copyright-owner", "Ada Q. Writer"])
        run(w + ["export", "set", "title", "The Whole Book"])
        run(w + ["export", "set", "cover_image", "_assets/cover.jpg"])
        exports = ms / "_exports"

        print("a graphics package of the whole book")
        code, out = run(w + ["export", "graphics"])
        check("export succeeds", code == 0, out)
        whole = exports / "The Whole Book - graphics.zip"
        check("it is one zip named for the book", whole.is_file(), out)
        with zipfile.ZipFile(whole) as z:
            names = sorted(n.split("/", 1)[1] for n in z.namelist())
            contents = z.read("The Whole Book - graphics/contents.md").decode("utf-8")
            lamp = z.read("The Whole Book - graphics/01-sermon-one.png")
        check("the cover and each picture, numbered in reading order",
              names == ["00-cover.jpg", "01-sermon-one.png",
                        "02-sermon-two.png", "contents.docx", "contents.md"], names)
        check("a picture is the stored file, untouched",
              lamp == (plates / "a-lamp-0000-0000-01.png").read_bytes())
        check("the contents page says where each picture sits and its size",
              "## 1. Sermon One" in contents and "one.md" not in contents
              and "300 x 200" in contents and "160 x 240" in contents, contents)
        check("and what it was meant to show, and its caption",
              "> A clay lamp in a tall niche, drawn in ink." in contents
              and "Caption printed under it: The lamp" in contents, contents)

        check("a recurring figure is named plainly, with the pictures it is in",
              "- Recurring figures in it: the keeper" in contents
              and "- **the keeper**: pictures 1, 2" in contents, contents)

        print("a graphics package of a part")
        code, out = run(w + ["export", "graphics", "--chapters", "two"])
        check("export succeeds", code == 0, out)
        with zipfile.ZipFile(exports / "The Whole Book - two - graphics.zip") as z:
            names = sorted(n.split("/", 1)[1] for n in z.namelist())
        check("only that part's pictures, with the cover",
              names == ["00-cover.jpg", "01-sermon-two.png",
                        "contents.docx", "contents.md"], names)
        code, out = run(w + ["export", "graphics", "--watermark", "X"])
        check("a docx option is turned away by name",
              code != 0 and "--watermark does not go with export graphics" in out, out)

        print("a proofreading copy")
        code, out = run(w + ["export", "docx", "--chapters", "one"])
        plain = exports / "The Whole Book - one.docx"
        before = plain.read_bytes()
        code, out = run(w + ["export", "proofread", "--chapters", "one"])
        check("export succeeds", code == 0, out)
        copy = exports / "The Whole Book - one - proofreading copy.docx"
        sheet = exports / "The Whole Book - one - style sheet.docx"
        check("the copy and its style sheet are written", copy.is_file() and sheet.is_file(), out)
        check("a plain Word export of the same part is left as it was",
              plain.read_bytes() == before)
        st = styles(copy)
        check("Times New Roman 12, double-spaced, unless told otherwise",
              'w:ascii="Times New Roman"' in st and '<w:sz w:val="24"/>' in st
              and 'w:line="480"' in st, st[:400])
        check("the author line from the file's metadata is not on the first page",
              'w:val="Author"' not in body(copy)
              and 'w:val="Author"' in body(plain))
        check("the copy holds the text", "Naught was given" in re.sub(r"<[^>]+>", "", body(copy)))
        md = (exports / "The Whole Book - one - style sheet.md").read_text(encoding="utf-8")
        check("with no notes from the author, the sheet asks the standard thing",
              "Please mark typographical errors" in md and "you write it" in out, md)
        check("a word capitalised inside a sentence is listed with both counts",
              "| Dead | 1 | 1 |" in md and "| Jerusalem | 1 |  |" in md, md)
        check("a sentence's first word and a small word are not listed",
              "| They |" not in md and "| The |" not in md and "| Naught |" not in md, md)
        check("old forms and hyphenated compounds are listed",
              "lest (1)" in md and "naught (1)" in md and "well-worn" in md, md)
        check("the list comma is counted, and rise is not taken for an -ise spelling",
              "of a list: used 1 time(s)" in md
              and "-ise or -ize: does not come up" in md, md)

        print("the author's notes, and the docx options")
        (exports / "style-sheet.md").write_text(
            "# Capitals\n\nThe Dead with a capital are this book's.\n", encoding="utf-8")
        code, out = run(w + ["export", "proofread", "--chapters", "one",
                             "--format", "size=14", "--watermark", "For P. Reader"])
        check("export succeeds", code == 0, out)
        named = exports / "The Whole Book - one - For P. Reader - proofreading copy.docx"
        check("a copy for a named reader is its own file", named.is_file(), out)
        st = styles(named)
        check("--format replaces one key and keeps the rest",
              '<w:sz w:val="28"/>' in st and 'w:ascii="Times New Roman"' in st
              and 'w:line="480"' in st, st[:400])
        md = (exports / "The Whole Book - one - For P. Reader - style sheet.md"
              ).read_text(encoding="utf-8")
        check("with the author's notes, the sheet is those notes alone",
              "# Capitals" in md and "The Dead with a capital are this book's." in md
              and "Please mark typographical errors" not in md
              and "How this text does things" not in md, md)
        check("the notes file itself is untouched",
              (exports / "style-sheet.md").read_text(encoding="utf-8").startswith("# Capitals"))
        code, out = run(w + ["export", "proofread", "--chapters", "one",
                             "--publishing-format", "shunn"])
        check("a publishing format replaces the proofreading format whole",
              code == 0 and (exports / "The Whole Book - one - shunn - proofreading copy.docx"
                             ).is_file(), out)
        print("a page whose heading is not printed")
        (ms / "toc.toml").write_text(
            TOC.replace('file = "one.md"\n', 'file = "one.md"\nheading = "hidden"\n')
               .replace('file = "two.md"\n', 'file = "two.md"\nheading = "plain"\n'),
            encoding="utf-8")
        code, out = run(w + ["export", "proofread"])
        check("export succeeds", code == 0, out)
        xml = body(exports / "The Whole Book - proofreading copy.docx")
        flat = re.sub(r"<[^>]+>", "", xml)
        heads = re.findall(r'<w:pStyle w:val="Heading1"\s*/>.*?</w:p>', xml, re.DOTALL)
        check("a hidden heading is left out of the Word copy, its text kept",
              "Sermon One" not in flat and "Naught was given" in flat, flat[:300])
        check("a plain heading is an ordinary paragraph, not a title",
              "Sermon Two" in flat
              and not any("Sermon Two" in h for h in heads), heads)
        check("each such page still starts on a new page",
              xml.count('<w:br w:type="page"') >= 2, xml.count('w:type="page"'))
        print("ALL PASS")
        return 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except AssertionError:
        sys.exit(1)
