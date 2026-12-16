"""`export epub`: what a reader's app shows. The book's own title, whole
or in part; one title page, with the author and the copyright line; a
chapter file and a contents entry per level-1 heading, an epigraph above
the heading set under it; a continuation
file inside the chapter before it; a file with no level-1 heading kept
on a page of its own; one file alone titled by its heading (#674).

Hermetic: a scratch workspace, pandoc locally, no network, no model.
Run: python3 tests/test_export_epub.py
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

FILES = {
    "title.md": "# **The Whole Book**\n\n*A subtitle*\n",
    "preface.md": "# Preface\n\nWhy this book.\n\n## The Title\n\nAbout the title.\n",
    "preface-more.md": "## The Background\n\nMore of the preface.\n",
    "one.md": "# Sermon One\n\nFirst.\n\n# Sermon Two\n\nSecond.\n",
    "note.md": "A page with no heading at all.\n",
    "two.md": "*An epigraph above the heading.*\n\n# The Last Chapter\n\nLast.\n",
}
TOC = "".join(f'[[chapter]]\nfile = "{name}"\n\n' for name in FILES)


def book(path: Path) -> dict:
    """The epub's parts: its chapter files in order, the contents entries
    as (file, text), the metadata title, and every file's text."""
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        texts = {n: z.read(n).decode() for n in names if n.endswith((".xhtml", ".opf"))}
    chapters = sorted(n for n in names if re.search(r"/ch\d+\.xhtml$", n))
    nav = next(texts[n] for n in names if n.endswith("nav.xhtml"))
    nav = nav[nav.index('epub:type="toc"'):]
    nav = nav[:nav.index("</nav>")]
    entries = [(href.split("#")[0].split("/")[-1], re.sub(r"<[^>]+>", "", label).strip())
               for href, label in re.findall(r'<a href="([^"]+)"[^>]*>(.*?)</a>', nav, re.S)]
    opf = next(texts[n] for n in names if n.endswith(".opf"))
    return {"chapters": chapters, "entries": entries, "names": names, "texts": texts,
            "title": re.search(r"<dc:title[^>]*>([^<]*)", opf).group(1)}


def main() -> int:
    if shutil.which("pandoc") is None:
        print("SKIP: pandoc not installed")
        return 0
    tmp = Path(tempfile.mkdtemp())
    try:
        ws, ms = tmp / "ws", tmp / "ws" / "Book"
        ms.mkdir(parents=True)
        for name, text in FILES.items():
            (ms / name).write_text(text, encoding="utf-8")
        (ms / "toc.toml").write_text(TOC, encoding="utf-8")
        w = ["--workspace", str(ws)]
        run(w + ["init", "--name", "Book", "--path", str(ms), "--extraction", "off"])
        run(w + ["manuscript", "set", "--author", "Ada Q. Writer",
                 "--copyright-owner", "Ada Q. Writer"])
        run(w + ["export", "set", "title", "The Whole Book"])
        run(w + ["export", "set", "continuation_level", "2"])

        print("part of the book")
        code, out = run(w + ["export", "epub", "--chapters", "title,preface,preface-more,one"])
        check("export succeeds", code == 0, out)
        part = ms / "_exports" / "The Whole Book - title+preface+preface-more+one.epub"
        check("the file is still named by its selection", part.is_file(), out)
        b = book(part)
        check("the reader sees the book's title, not the file's name",
              b["title"] == "The Whole Book", b["title"])
        check("no text of the book carries the selection",
              not any("title+preface" in t for t in b["texts"].values()))
        check("no second, generated title page",
              not any(n.endswith("title_page.xhtml") for n in b["names"]), b["names"])
        first = b["texts"][b["chapters"][0]]
        check("the title page names the author and the copyright",
              "authorlm-book-title" in first and "Ada Q. Writer" in first
              and "Copyright ©" in first, first)
        check("a chapter file per level-1 heading: title, preface, two sermons",
              len(b["chapters"]) == 4, b["chapters"])
        labels = [label for _, label in b["entries"]]
        check("each has its contents entry, in order",
              [x for x in labels if x in ("The Whole Book", "Preface", "Sermon One", "Sermon Two")]
              == ["The Whole Book", "Preface", "Sermon One", "Sermon Two"], labels)
        where = dict((label, name) for name, label in b["entries"])
        check("the continuation file is inside the preface's chapter",
              where["The Background"] == where["Preface"] == where["The Title"], b["entries"])

        print("the whole book")
        code, out = run(w + ["export", "epub"])
        check("export succeeds", code == 0, out)
        b = book(ms / "_exports" / "The Whole Book.epub")
        check("six files, five chapters: the note has no level-1 heading",
              len(b["chapters"]) == 5, b["chapters"])
        last = next(t for t in b["texts"].values() if "An epigraph above" in t)
        check("a chapter with an epigraph above its heading has its entry, "
              "and the epigraph sits under the heading in that chapter",
              "The Last Chapter" in [label for _, label in b["entries"]]
              and "Sermon Two" not in last
              and last.index("The Last Chapter</h1>") < last.index("An epigraph above")
              < last.index("Last."), last[-600:])
        held = next(t for t in b["texts"].values() if "no heading at all" in t)
        check("the note stays with the chapter before it, on a page of its own",
              "Sermon Two" in held and 'class="authorlm-file' in held)

        print("one file alone")
        code, out = run(w + ["export", "epub", "--file", "two.md"])
        check("export succeeds", code == 0, out)
        b = book(ms / "_exports" / "two.epub")
        check("it is titled by its heading", b["title"] == "The Last Chapter", b["title"])
        check("and keeps the generated title page, having none of its own",
              any(n.endswith("title_page.xhtml") for n in b["names"]), b["names"])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("ALL PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
