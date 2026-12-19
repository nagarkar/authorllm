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
FRONT = ("title.md", "preface.md", "preface-more.md")
TOC = "".join(f'[[chapter]]\nfile = "{name}"\n'
              + ('matter = "front"\n' if name in FRONT else "") + "\n"
              for name in FILES)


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
    with zipfile.ZipFile(path) as z:
        css = "\n".join(z.read(n).decode() for n in names if n.endswith(".css"))
    return {"chapters": chapters, "entries": entries, "names": names, "texts": texts,
            "css": css, "nav": " ".join(label for _file, label in entries),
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
        run(w + ["export", "set", "description", "A book in six files."])

        print("part of the book")
        code, out = run(w + ["export", "epub", "--chapters", "title,preface,preface-more,one"])
        check("export succeeds", code == 0, out)
        part = ms / "_exports" / "The Whole Book - title+preface+preface-more+one.epub"
        check("the file is still named by its selection", part.is_file(), out)
        b = book(part)
        check("the reader sees the book's title, not the file's name",
              b["title"] == "The Whole Book", b["title"])
        check("the package says what the book is",
              "<dc:description>A book in six files.</dc:description>"
              in next(t for n, t in b["texts"].items() if n.endswith(".opf")))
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
        check("each chapter has its contents entry, in order; the title page has none",
              [x for x in labels if x in ("The Whole Book", "Preface", "Sermon One", "Sermon Two")]
              == ["Preface", "Sermon One", "Sermon Two"], labels)
        nav = next(t for n, t in b["texts"].items() if n.endswith("nav.xhtml"))
        marks = nav[nav.index('epub:type="landmarks"'):]
        check("the title page and the preface are front matter; the body starts at Sermon One",
              'epub:type="frontmatter"' in first
              and 'epub:type="frontmatter"' in b["texts"][b["chapters"][1]]
              and 'epub:type="bodymatter"' in b["texts"][b["chapters"][2]], first[:600])
        check("the landmarks name the contents and the body's first page",
              'epub:type="toc"' in marks
              and f'href="text/{b["chapters"][2].rsplit("/", 1)[-1]}" epub:type="bodymatter"' in marks,
              marks)
        opf = next(t for n, t in b["texts"].items() if n.endswith(".opf"))
        order = re.findall(r'<itemref\b[^>]*idref="([^"]+)"', opf)
        check("the contents page is read after the title page and before the preface",
              "nav" in order and order.index("nav") == order.index("ch001_xhtml") + 1
              and order.index("nav") < order.index("ch002_xhtml"), order)
        if shutil.which("epubcheck") is None:
            print("SKIP: epubcheck is not installed, so the built book is not validated")
        else:
            import subprocess
            done = subprocess.run(["epubcheck", str(part)], capture_output=True, text=True)
            check("epubcheck finds no error in the built book",
                  done.returncode == 0, (done.stdout + done.stderr)[-1500:])
        where = dict((label, name) for name, label in b["entries"])
        check("the continuation file is inside the preface's chapter",
              where["The Background"] == where["Preface"] == where["The Title"], b["entries"])

        print("a contents list of chapters only")
        ncx = lambda path: next((zipfile.ZipFile(path).read(n).decode()
                                 for n in zipfile.ZipFile(path).namelist()
                                 if n.endswith("toc.ncx")), "")
        check("by default the device's menu names the headings inside a chapter too",
              "The Title" in ncx(part) and "Sermon Two" in ncx(part), ncx(part))
        code, out = run(w + ["export", "show"])
        check("export show names the setting and its default",
              "contents_show_subheadings = true" in out, out)
        code, out = run(w + ["export", "set", "contents_show_subheadings", "sometimes"])
        check("a value that is neither true nor false is turned away",
              code != 0 and "true or false" in out, out)
        code, out = run(w + ["export", "set", "contents_show_subheadings", "False"])
        check("false is taken in any case", code == 0 and out.strip().endswith("= false"), out)
        code, out = run(w + ["export", "epub", "--chapters", "title,preface,preface-more,one"])
        check("export succeeds", code == 0, out)
        b = book(part)
        labels = [label for _, label in b["entries"]]
        check("with contents_show_subheadings = false the contents page lists each "
              "level-1 heading and nothing inside a chapter",
              labels == ["Preface", "Sermon One", "Sermon Two"], labels)
        check("and the device's menu lists the same",
              "The Title" not in ncx(part) and "The Background" not in ncx(part)
              and all(x in ncx(part) for x in ("Preface", "Sermon One", "Sermon Two")), ncx(part))
        check("the headings themselves are still in the book",
              any("The Title</h2>" in t for t in b["texts"].values())
              and any("The Background</h2>" in t for t in b["texts"].values()))
        run(w + ["export", "set", "contents_show_subheadings", "true"])
        code, out = run(w + ["export", "epub", "--chapters", "title,preface,preface-more,one"])
        check("set back to true, the headings inside a chapter are listed again",
              code == 0 and "The Title" in [label for _, label in book(part)["entries"]], out)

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

        print("a sold ebook: pictures, notes, identity")
        from PIL import Image
        plates = ms / "_illustrations"
        (plates / "prompts").mkdir(parents=True)
        Image.effect_noise((1536, 1024), 60).convert("RGB").save(plates / "a-lamp-0000-0000-01.png")
        (plates / "prompts" / "a-lamp.md").write_text(
            'A clay lamp in a "tall" niche. Ink engraving on parchment.\n', encoding="utf-8")
        (ms / "one.md").write_text(
            "# Sermon One\n\n[Illustration: A clay lamp… ⇢ a-lamp.md]\n"
            "![](_illustrations/a-lamp-0000-0000-01.png)\n\nFirst.[^n]\n\n"
            "[Voice: narrator]\n\nThe listeners stirred, and one *of them* asked:\n\n"
            "[Voice: the_dead]\n\n“Speak plainly!”\n\n[Voice: narrator]\n\n"
            "[Only: audio]\n\nThis is the end of Sermon One.\n\n[/Only]\n\n"
            "[^n]: A note.\n\n# Sermon Two\n\nSecond.\n", encoding="utf-8")
        code, out = run(w + ["export", "epub", "--chapters", "title,one"])
        check("export succeeds", code == 0, out)
        sold = ms / "_exports" / "The Whole Book - title+one.epub"
        b = book(sold)
        page = next(t for t in b["texts"].values() if "Sermon One</h1>" in t)
        told = re.findall(r'<div class="authorlm-narration">(.*?)</div>', page, re.S)
        check("what the narrator tells is set apart, and nothing else is",
              len(told) == 1 and "The listeners stirred" in told[0]
              and "Speak plainly" not in told[0] and "First." not in told[0], page)
        check("no voice line and no audiobook-only line reaches the reader",
              "[Voice" not in page and "This is the end" not in page
              and "Speak plainly" in page, page)
        check("the stylesheet sets the narrator's part in italics with space above",
              any(".authorlm-narration" in z for z in [__import__("zipfile").ZipFile(sold).read(n).decode()
                                                       for n in b["names"] if n.endswith(".css")]))
        check("the picture says its description's first sentence to a screen reader",
              "alt=\"A clay lamp in a 'tall' niche.\"" in page.replace("&#39;", "'"), page)
        check("it is a JPEG in the book, and no figure caption was made of the description",
              any(n.endswith(".jpg") for n in b["names"])
              and not any(n.endswith(".png") for n in b["names"])
              and "<figcaption" not in page, b["names"])
        from authorlm.epub_finish import alt_attribute
        check("a sentence that only gives the picture's shape is passed over",
              alt_attribute("A tall upright picture. A stone niche with a lamp.")
              == '{alt="A stone niche with a lamp."}'
              and alt_attribute("A tall ladder standing free.")
              == '{alt="A tall ladder standing free."}')
        from authorlm.illus import _tag_line, parse_tag
        worded = parse_tag("[Illustration: A clay lamp… ⇢ a-lamp.md | cast: ego "
                           "| alt: A lamp burns in a niche. A statue lies broken below.]")
        check("a tag's alt words are read whole, beside its other options",
              worded["alt"] == "A lamp burns in a niche. A statue lies broken below."
              and worded["cast"] == ["ego"] and worded["ref"] == "a-lamp.md", worded)
        check("the author's alt words go to the screen reader entire",
              alt_attribute(worded["alt"], whole=True)
              == '{alt="A lamp burns in a niche. A statue lies broken below."}')
        sized = parse_tag("[Illustration: A clay lamp… ⇢ a-lamp.md | size: 60% | alt: A lamp.]")
        check("a tag's size is read beside its other options, with or without the sign",
              sized["size"] == "60%" and sized["alt"] == "A lamp." and sized["ref"] == "a-lamp.md"
              and parse_tag("[Illustration: A lamp | size: 100]")["size"] == "100%"
              and worded["size"] is None, sized)
        check("a size that is not a share of the page is not taken, and is kept to be named",
              all(parse_tag(f"[Illustration: A lamp | size: {bad}]")["size"] is None
                  and parse_tag(f"[Illustration: A lamp | size: {bad}]")["bad_size"] == bad
                  for bad in ("5%", "140%", "small", "3in")))
        check("a rewritten tag keeps its size",
              parse_tag(_tag_line("A clay lamp…", "a-lamp.md", None, None, None,
                                  None, "A lamp.", "60%"))["size"] == "60%")
        for written in ("huge", "60", ""):
            again = parse_tag(_tag_line("A clay lamp…", "a-lamp.md", None, None, None, None, None,
                                        parse_tag(f"[Illustration: A lamp | size: {written}]")["size_text"]))
            check(f"a rewritten tag keeps a size written as '{written}', readable or not",
                  again["size_text"] == written and again["ref"] == "a-lamp.md", again)
        check("a tag with no size gains none in a rewrite",
              "size" not in _tag_line("A lamp…", "a-lamp.md", None, None, None, None, None,
                                      worded["size_text"]))
        check("a rewritten tag keeps its alt words",
              parse_tag(_tag_line("A clay lamp…", "a-lamp.md", None, None, ["ego"],
                                  None, worded["alt"]))["alt"] == worded["alt"])
        check("the manuscript's own picture is untouched",
              (plates / "a-lamp-0000-0000-01.png").is_file())
        check("the book is smaller than its picture file",
              sold.stat().st_size < (plates / "a-lamp-0000-0000-01.png").stat().st_size)
        check("the note links back to its marker",
              'href="#fnref1" role="doc-backlink"' in page and 'id="fnref1"' in page, page)
        css = "".join(zipfile.ZipFile(sold).read(n).decode() for n in b["names"] if n.endswith(".css"))
        check("a picture is held within the page", "max-width: 100%" in css and "max-height" in css)
        check("only the title heading is enlarged, not the whole title page, "
              "and a note's marker is a small raised figure",
              "h1.authorlm-book-title" in css and "\n.authorlm-book-title {" not in css
              and "a.footnote-ref" in css and "vertical-align: super" in css)
        check("the way back is a text arrow, not an emoji", "↩\ufe0e</a>" in page, page[-400:])
        nav = next(t for n, t in b["texts"].items() if n.endswith("nav.xhtml"))
        check("the contents page is headed Contents", ">Contents<" in nav, nav[:600])
        ident = lambda path: re.search(r"<dc:identifier[^>]*>([^<]*)", next(
            t for n, t in book(path)["texts"].items() if n.endswith(".opf"))).group(1)
        first_id = ident(sold)
        run(w + ["export", "epub", "--chapters", "title,one"])
        check("a rebuild is the same book", ident(sold) == first_id and first_id.startswith("urn:uuid:"),
              first_id)
        with zipfile.ZipFile(sold) as z:
            check("the file is still a valid package: mimetype first, stored",
                  z.infolist()[0].filename == "mimetype"
                  and z.infolist()[0].compress_type == zipfile.ZIP_STORED)

        print("a picture made smaller, so its page holds the words under it")
        one_before = (ms / "one.md").read_text(encoding="utf-8")
        img = lambda: re.search(r"<img\b[^>]*>", next(
            t for t in book(sold)["texts"].values() if "Sermon One</h1>" in t)).group(0)
        check("without a size the picture carries no width of its own", "width" not in img(), img())
        (ms / "one.md").write_text(one_before.replace(
            "⇢ a-lamp.md]", "⇢ a-lamp.md | size: 60%]"), encoding="utf-8")
        code, out = run(w + ["export", "epub", "--chapters", "title,one"])
        check("with size: 60% the picture is 60% of the page's width, and still says its words",
              code == 0 and re.search(r'style="[^"]*width:\s*60(\.0)?%', img()) is not None
              and 'alt="A clay lamp in a' in img() and "height:" not in img(), (out, img()))
        (ms / "one.md").write_text(one_before.replace(
            "⇢ a-lamp.md]", "⇢ a-lamp.md | size: huge]"), encoding="utf-8")
        code, out = run(w + ["export", "epub", "--chapters", "title,one"])
        check("a size that cannot be read is named, and the picture is set full width",
              code == 0 and "picture size 'huge'" in out and "width" not in img(), (out, img()))
        (ms / "one.md").write_text(one_before.replace(
            "⇢ a-lamp.md]", "⇢ a-lamp.md | size: ]"), encoding="utf-8")
        code, out = run(w + ["export", "epub", "--chapters", "title,one"])
        check("a size left empty is named too",
              code == 0 and "picture size ''" in out and "width" not in img(), (out, img()))
        (ms / "one.md").write_text(one_before, encoding="utf-8")
        run(w + ["export", "epub", "--chapters", "title,one"])

        print("an engraving melds into a white page")
        import io
        Image.new("RGB", (1536, 1024), (236, 221, 190)).save(plates / "a-lamp-0000-0000-01.png")
        corner = lambda: Image.open(io.BytesIO(next(
            zipfile.ZipFile(sold).read(n) for n in zipfile.ZipFile(sold).namelist()
            if n.endswith(".jpg") and "cover" not in n))).getpixel((20, 20))
        run(w + ["export", "epub", "--chapters", "title,one"])
        check("by default a picture keeps its paper", max(corner()) < 245 and corner()[2] < 200, corner())
        run(w + ["export", "set", "picture_paper", "white"])
        code, out = run(w + ["export", "epub", "--chapters", "title,one"])
        check("with picture_paper = white the paper is white in the book",
              code == 0 and min(corner()) >= 250, (out, corner()))
        check("and the manuscript's own picture still has its paper",
              Image.open(plates / "a-lamp-0000-0000-01.png").getpixel((20, 20)) == (236, 221, 190))
        from PIL import ImageDraw
        emblem = Image.new("RGB", (1536, 1024), (236, 221, 190))
        ImageDraw.Draw(emblem).rectangle((500, 450, 1000, 570), fill=(30, 25, 20))
        emblem.save(plates / "a-lamp-0000-0000-01.png")
        run(w + ["export", "epub", "--chapters", "title,one"])
        size = Image.open(io.BytesIO(next(
            zipfile.ZipFile(sold).read(n) for n in zipfile.ZipFile(sold).namelist()
            if n.endswith(".jpg") and "cover" not in n))).size
        check("a small drawing loses the empty paper around it, keeping a margin",
              600 < size[0] < 700 and 200 < size[1] < 300, size)
        run(w + ["export", "set", "picture_paper", ""])

        print("a book with a copyright page")
        (ms / "rights.md").write_text(
            "# Copyright\n\nCopyright © 2026 Ada Q. Writer. All rights reserved.\n",
            encoding="utf-8")
        code, out = run(w + ["export", "epub", "--chapters", "title,one",
                             "--page", "rights.md:after=title.md"])
        check("export succeeds", code == 0, out)
        b = book(next((ms / "_exports").glob("*rights*.epub"), sold))
        first = b["texts"][b["chapters"][0]]
        check("the title page names the author and leaves the rights to that page",
              "Ada Q. Writer" in first and "Copyright ©" not in first
              and any("All rights reserved" in t for t in b["texts"].values()), first)

        print("a page whose heading is not printed as a title")
        toc_path = ms / "toc.toml"
        toc_before = toc_path.read_text(encoding="utf-8")
        (ms / "dedication.md").write_text(
            "# Dedication\n\n*To the reader*\n", encoding="utf-8")
        (ms / "close.md").write_text(
            "# **This is the end of the book.**\n\nMore follows.\n",
            encoding="utf-8")
        toc_path.write_text(
            toc_before.rstrip("\n")
            + '\n\n[[chapter]]\nfile = "rights.md"\nmatter = "front"\n'
              'heading = "hidden"\n'
            + '\n[[chapter]]\nfile = "dedication.md"\nmatter = "front"\n'
              'heading = "hidden"\n'
            + '\n[[chapter]]\nfile = "close.md"\nheading = "plain"\n',
            encoding="utf-8")
        code, out = run(w + ["export", "epub", "--chapters",
                             "title,rights,dedication,one,close"])
        check("export succeeds", code == 0, out)
        b = book(max((ms / "_exports").glob("*.epub"),
                     key=lambda p: p.stat().st_mtime))
        whole = "\n".join(b["texts"][c] for c in b["chapters"])
        check("the copyright heading carries the hidden class",
              re.search(r'<h1[^>]*class="[^"]*authorlm-heading-hidden[^"]*"[^>]*>'
                        r'\s*Copyright', whole) is not None, whole[:600])
        check("the dedication is marked as one, with its heading hidden",
              re.search(r'<section[^>]*class="[^"]*authorlm-dedication', whole)
              is not None
              and re.search(r'<h1[^>]*authorlm-heading-hidden[^>]*>\s*Dedication',
                            whole) is not None, whole[:600])
        check("a dedication stands alone: no epigraph class on it",
              "authorlm-epigraph-page" not in whole)
        check("the closing line is an ordinary paragraph with the plain class, no heading",
              re.search(r'<p[^>]*authorlm-heading-plain', whole) is not None
              and re.search(r'<h1[^>]*authorlm-heading-plain', whole) is None)
        check("the stylesheet hides the one and sets the other as text",
              "h1.authorlm-heading-hidden" in b["css"]
              and ".authorlm-heading-plain" in b["css"], b["css"][-400:])
        check("the contents list still names the hidden pages",
              "Copyright" in b["nav"] and "Dedication" in b["nav"], b["nav"])
        (ms / "epigraph.md").write_text(
            "# Epigraph\n\n*A line from elsewhere.*\n\n— Its Author\n",
            encoding="utf-8")
        toc_path.write_text(
            toc_before.rstrip("\n")
            + '\n\n[[chapter]]\nfile = "epigraph.md"\nmatter = "front"\n'
              'heading = "hidden"\n', encoding="utf-8")
        code, out = run(w + ["export", "epub", "--chapters", "title,epigraph,one"])
        check("export succeeds", code == 0, out)
        b = book(max((ms / "_exports").glob("*.epub"),
                     key=lambda p: p.stat().st_mtime))
        whole = "\n".join(b["texts"][c] for c in b["chapters"])
        check("an epigraph page is marked as one and left out of the contents",
              re.search(r'<section[^>]*class="[^"]*authorlm-epigraph-page', whole)
              is not None and "Epigraph" not in b["nav"]
              and "A line from elsewhere." in whole, b["nav"])
        toc_path.write_text(
            toc_before.rstrip("\n")
            + '\n\n[[chapter]]\nfile = "rights.md"\nheading = "gone"\n',
            encoding="utf-8")
        code, out = run(w + ["export", "epub", "--chapters", "title,rights,one"])
        check("a misspelt value stops the export and names the file",
              code != 0 and "rights.md" in out and "hidden" in out, out)
        toc_path.write_text(toc_before, encoding="utf-8")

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
