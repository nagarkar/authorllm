"""`export docx|pdf|epub --publishing-format NAME` (publishing_format):
a named stylesheet laid over an export. Shunn in Word: margins, the
running header off the title page, the contact block and word count, the
centered # for a scene break, the rule above a file's notes left alone;
Chicago's double-spaced notes; a print PDF and an epub build; the errors.

Hermetic: a scratch workspace, pandoc locally, no network, no model.
Run: python3 tests/test_export_publishing_format.py
"""
from __future__ import annotations

import shutil
import sys
import tempfile
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

import test_passes  # noqa: E402,F401  (pins config/.env away from the real ones)

from authorlm import docx_style, publishing_format as pubfmt  # noqa: E402
from test_export_docx_format import check, run  # noqa: E402

CHAPTER = """# The First Chapter

Body text that runs on.[^1]

---

After the break, a second paragraph.

---

[^1]: A footnote.
"""


def part(styles: str, sid: str) -> str:
    s = styles[styles.index(f'w:styleId="{sid}"'):]
    return s[:s.index("</w:style>")]


def main() -> int:
    print("the stylesheets")
    check("shunn and chicago are listed", {"shunn", "chicago"} <= set(pubfmt.names()))
    for name in pubfmt.names():
        pubfmt.load(name)
    check("every stylesheet loads, and doctor says so",
          pubfmt.doctor_check()["ok"])
    text, n = pubfmt.scene_breaks(CHAPTER, "#", "docx")
    check("one scene break replaced, the rule above the notes kept",
          n == 1 and "\\#" in text and text.count("\n---\n") == 1, text)
    check("a setext underline is not a break",
          pubfmt.scene_breaks("Title\n---\n\nText\n", "#", "docx")[1] == 0)
    check("words are counted without markup",
          pubfmt.word_count("::: {.x}\nOne two [three](http://a.b/c d).[^1]\n:::\n") == 3)
    shunn = pubfmt.load("shunn")
    check("the first essay drops too in a print PDF",
          pubfmt.latex_title_page(shunn, "T", "A", [], 0).rstrip().endswith(
              "\\vspace*{2.5in}\n```")
          and "indentfirst" in pubfmt.latex_header(shunn, "A", "T"))
    check("rounded to the stylesheet's step", pubfmt.rounded(121_640, 1000) == 122_000)
    check("the header splits at the page number",
          pubfmt.header_text(pubfmt.load("shunn"), "Nagar", "Sermons")
          == ("Nagar / Sermons / ", ""))

    if shutil.which("pandoc") is None:
        print("SKIP: pandoc not installed")
        return 0
    tmp = Path(tempfile.mkdtemp())
    try:
        ws, ms = tmp / "ws", tmp / "ws" / "Book"
        ms.mkdir(parents=True)
        (ms / "one.md").write_text(CHAPTER, encoding="utf-8")
        (ms / "toc.toml").write_text('[[chapter]]\nfile = "one.md"\n', encoding="utf-8")
        w = ["--workspace", str(ws)]
        run(w + ["init", "--name", "Book", "--path", str(ms), "--extraction", "off"])
        run(w + ["manuscript", "set", "--author", "Ada Q. Writer"])
        run(w + ["export", "set", "contact", "Ada Q. Writer | 1 Main St | Town | ada@example.com"])
        run(w + ["export", "set", "short_title", "Book"])

        print("shunn, Word")
        code, out = run(w + ["export", "docx", "--publishing-format", "shunn"])
        check("export succeeds", code == 0, out)
        docx = ms / "_exports" / "Book - shunn.docx"
        check("its own file, named by the format", docx.is_file(), out)
        with zipfile.ZipFile(docx) as z:
            styles = z.read("word/styles.xml").decode()
            doc = z.read("word/document.xml").decode()
            hdr = z.read(docx_style.HEADER_PART).decode()
            names = set(z.namelist())
        check("Times New Roman 12, double spaced",
              'w:ascii="Times New Roman"' in styles and '<w:sz w:val="24"/>' in styles
              and 'w:line="480"' in styles)
        check("one-inch margins", 'w:top="1440" w:right="1440" w:bottom="1440" w:left="1440"' in doc)
        check("the header reads surname / short title / page, top right",
              "Writer / Book / " in hdr and " PAGE " in hdr and 'w:val="right"' in hdr, hdr)
        check("no header on the title page, no footer part",
              "<w:titlePg/>" in doc and docx_style.FOOTER_PART not in names)
        sect = doc[doc.rindex("<w:sectPr"):]
        check("section properties in schema order",
              sect.index("headerReference") < sect.index("pgMar") < sect.index("titlePg"), sect)
        check("the contact block and the word count lead",
              doc.index("Ada Q. Writer") < doc.index("1 Main St") < doc.index("The First Chapter")
              and "about 1,000 words" in doc)
        check("the title in capitals, the byline under it",
              "BOOK" in doc and "by Ada Q. Writer" in doc)
        check("the scene break is a centered #",
              'w:val="SceneBreak"' in doc and 'w:jc w:val="center"' in part(styles, "SceneBreak"))
        check("each essay drops part way down the page",
              'w:before="3600"' in part(styles, "Heading1"))
        check("headings are black, not the accent colour",
              "<w:color " not in part(styles, "Heading1"))
        check("first paragraphs are indented too",
              'w:firstLine="720"' in part(styles, "FirstParagraph"))
        check("the text starts at page 1", '<w:pgNumType w:start="0"/>' in doc)
        check("no blank page: the title page's break is left out before a heading",
              '<w:br w:type="page"/>' not in doc)
        check("pandoc's Author line, a repeat of the byline, is gone",
              'w:val="Author"' not in doc)
        check("notes stay single", 'w:line="240"' in part(styles, "FootnoteText"))
        check("--format keys win over the stylesheet",
              run(w + ["export", "docx", "--publishing-format", "shunn",
                       "--format", "size=11"])[0] == 0
              and '<w:sz w:val="22"/>' in zipfile.ZipFile(docx).read("word/styles.xml").decode())

        print("chicago, Word")
        code, out = run(w + ["export", "docx", "--publishing_format", "chicago"])
        check("the underscore spelling works too", code == 0, out)
        with zipfile.ZipFile(ms / "_exports" / "Book - chicago.docx") as z:
            styles = z.read("word/styles.xml").decode()
            doc = z.read("word/document.xml").decode()
        check("notes double spaced", 'w:line="480"' in part(styles, "FootnoteText"))
        check("a plain title page: no word count", "words" not in doc[:doc.index("The First Chapter")])
        check("the scene break is * * *", "* * *" in doc)

        print("shunn, epub")
        code, out = run(w + ["export", "epub", "--publishing-format", "shunn"])
        check("epub builds and names what it left out",
              code == 0 and "running_header" in out and "title_page" in out, out)
        css = (ms / "_exports" / "Book - shunn.format.css").read_text()
        check("its stylesheet sets the indent and the scene break",
              "text-indent" in css and ".scene-break" in css)

        print("shunn, PDF")
        code, out = run(w + ["export", "pdf", "--publishing-format", "shunn"])
        check("a review PDF is turned away, naming --print-ready",
              code == 1 and "--print-ready" in out, out)
        if shutil.which("xelatex"):
            code, out = run(w + ["export", "pdf", "--print-ready", "--publishing-format", "shunn"])
            check("a print PDF builds", code == 0 and (ms / "_exports" / "Book - shunn.print.pdf").is_file(), out)
        else:
            print("  [skip] xelatex not installed")

        print("errors")
        code, out = run(w + ["export", "docx", "--publishing-format", "mla"])
        check("an unknown format names the known ones",
              code == 1 and "shunn" in out and "chicago" in out, out)
        code, out = run(w + ["export", "md", "--publishing-format", "shunn"])
        check("md takes no publishing format", code == 1, out)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
