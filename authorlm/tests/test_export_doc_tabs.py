"""`export docx --upload --as-doc`: a Google Doc with a tab per file
(nagarkar/authorllm#599), and `--page`, which adds a page the book lacks.

Hermetic: a scratch workspace, real pandoc builds, and `_fake_google`, which
keeps text at real indexes; no network, no model, no spend.
Run: python3 tests/test_export_doc_tabs.py
"""
from __future__ import annotations

import contextlib
import io
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

# test_passes pins the config/.env/client lookups away from the real ones.
import test_passes  # noqa: E402,F401

from _fake_google import FakeGoogle, Tab  # noqa: E402
from authorlm import api, doc_tabs, export, gdocs  # noqa: E402
from authorlm.cli import main as cli_main  # noqa: E402

MARK = "Review copy for Ann · not for sharing"
FILES = {
    "title.md": "# The *Little* Book\n\nBy Someone\n",
    "preface.md": "# Preface: Why\n\nFirst **bold** words.[^1] And *more* 😀 words.\n\n"
                  "[^1]: A note in the *preface*.\n",
    "part1.md": "# Part One\n\nWhat the part is for.\n",
    "wood.md": "# The Wood\n\nBefore.\n\n![A tree](_pictures/tree.png)\n\n"
               "- one\n- two\n    - under two\n- three\n\nAfter.[^1]\n\n"
               "[^1]: A note in the wood.\n",
    "lake.md": "# The Lake\n\n| Fish | Count |\n|---|---|\n| Pike | 3 |\n\n"
               "1. first\n2. second\n\nThe end.[^1]\n\n[^1]: A note at the lake.\n",
    "boat.md": "# The Boat\n\nIn the lake.\n",
    "oar.md": "## The Oar\n\nIn the boat.\n",
    "part2.md": "# Part Two\n\nLater.\n",
}
PARENTS = {"wood.md": "part1.md", "lake.md": "part1.md", "boat.md": "lake.md",
           "oar.md": "boat.md"}


def toc(names, parents) -> str:
    return "\n".join(f'[[chapter]]\nfile = "{n}"\n' + (
        f'parent = "{parents[n]}"\n' if n in parents else "") for n in names)


NOTE = "# A Note to Readers\n\nThank you.[^1]\n\n[^1]: Truly.\n"


@unittest.skipUnless(shutil.which("pandoc"), "pandoc is not on PATH")
class DocTabsTests(unittest.TestCase):

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.ws, self.ms = self.tmp / "ws", self.tmp / "ws" / "Little"
        (self.ms / "_drafts").mkdir(parents=True)
        (self.ms / "_pictures").mkdir()
        from PIL import Image
        Image.new("RGB", (40, 30), "green").save(self.ms / "_pictures/tree.png")
        for name, text in FILES.items():
            (self.ms / name).write_text(text, encoding="utf-8")
        (self.ms / "toc.toml").write_text(toc(FILES, PARENTS), encoding="utf-8")
        (self.ms / "_drafts" / "note.md").write_text(NOTE, encoding="utf-8")
        self.google = FakeGoogle()
        self.saved = gdocs.get_service, gdocs.get_docs_service
        gdocs.get_service = gdocs.get_docs_service = lambda *a, **k: self.google
        with contextlib.redirect_stdout(io.StringIO()):
            cli_main(["--workspace", str(self.ws), "init", "--name", "Little",
                      "--path", str(self.ms), "--extraction", "off"])

    def tearDown(self):
        gdocs.get_service, gdocs.get_docs_service = self.saved
        shutil.rmtree(self.tmp, ignore_errors=True)

    def cli(self, *argv: str, code: int = 0) -> str:
        """Run the CLI, check its exit code, return what it printed."""
        out, got = io.StringIO(), 0
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            try:
                cli_main(["--workspace", str(self.ws), *argv])
            except SystemExit as stop:
                got = stop.code or 0
                if isinstance(got, str):
                    out.write(got)
                    got = 1
        self.assertEqual(got, code, out.getvalue())
        return out.getvalue()

    def to_doc(self, *argv: str, **kw) -> tuple[str, str]:
        """(Doc id, output) of a Google Doc export."""
        out = self.cli("export", "docx", "--upload", "--as-doc", *argv, **kw)
        ids = [d for d, x in self.google.docs.items() if x["tabs"]
               and x["name"] != "AuthorLM export template"]
        return (ids[-1] if ids else ""), out

    def template(self, tabs: int) -> str:
        """A template Doc whose tab was duplicated by hand."""
        self.cli("export", "doc-template")
        doc = next(i for i, d in self.google.docs.items() if d["tabs"])
        import copy
        for _ in range(tabs - 1):
            twin = copy.deepcopy(self.google.docs[doc]["tabs"][0])
            twin.id = self.google.new_id("t")
            self.google.docs[doc]["tabs"].append(twin)
        return doc

    # -- the tabs

    def test_one_tab_per_file_nested_like_the_contents(self):
        doc, out = self.to_doc()
        self.assertEqual(self.google.outline(doc), [
            (0, "The Little Book"), (0, "Preface: Why"), (0, "Part One"),
            (1, "The Wood"), (1, "The Lake"), (2, "The Boat"),
            (2, "The Oar"),          # Google nests three deep, the book four
            (0, "Part Two")])
        self.assertRegex(out, rf"(?m)^Uploaded on Drive: \S+/{doc}/edit$")
        self.assertIn("  tab:   The Wood", out)

    def test_a_selection_gives_that_selection_only(self):
        doc, _ = self.to_doc("--chapters", "title,lake")
        self.assertEqual(self.google.outline(doc), [
            (0, "The Little Book"), (0, "The Lake"), (1, "The Boat"),
            (2, "The Oar")])

    def test_every_tab_has_its_own_files_content(self):
        doc, out = self.to_doc()
        g = self.google
        self.assertEqual(g.paragraphs(doc, "Preface: Why"), [
            ("HEADING_1", "Preface: Why"),
            ("NORMAL_TEXT", "First bold words.[note] And more 😀 words.")])
        self.assertEqual(g.styled(doc, "Preface: Why", "bold"), "bold")
        self.assertEqual(g.styled(doc, "Preface: Why", "italic"), "more")
        self.assertEqual([t for _, t in g.paragraphs(doc, "The Wood")], [
            "The Wood", "Before.", "[picture]", "A tree", "one", "two", "under two",
            "three", "After.[note]"])
        self.assertEqual([t for _, t in g.paragraphs(doc, "The Lake")], [
            "The Lake", "Fish", "Count", "Pike", "3", "first", "second",
            "The end.[note]"])
        self.assertNotIn(export.PAGE_MARK, json.dumps(g.render(doc)))
        self.assertNotIn("not kept", out)
        for tab in g.docs[doc]["tabs"]:
            self.assertEqual(tab.style["documentFormat"], {"documentMode": "PAGES"})

    def test_footnotes_are_real_and_stay_with_their_file(self):
        doc, _ = self.to_doc()
        for title, words in (("Preface: Why", "A note in the preface."),
                             ("The Wood", "A note in the wood."),
                             ("The Lake", "A note at the lake.")):
            tab = self.google.tab(doc, title)
            refs = [u["note"] for u in tab.parts[""] if "note" in u]
            self.assertEqual(len(refs), 1, title)
            self.assertEqual([t.strip() for _, t in self.google.paragraphs(
                doc, title, refs[0])], [words])

    def test_pictures_and_lists_are_real(self):
        doc, _ = self.to_doc()
        tab = self.google.tab(doc, "The Wood")
        shown = [tab.objects[u["pic"]] for u in tab.parts[""] if "pic" in u]
        self.assertEqual(len(shown), 1)
        self.assertTrue(shown[0]["size"])
        levels = [u["b"]["nestingLevel"] for u in tab.parts[""]
                  if u.get("c") == "\n" and u["b"]]
        self.assertEqual(levels, [0, 0, 1, 0])
        lake = self.google.tab(doc, "The Lake")
        self.assertEqual({x.get("preset") for x in lake.lists.values()},
                         {"NUMBERED_DECIMAL_ALPHA_ROMAN"})

    def test_an_equation_is_kept_as_its_tex_and_said(self):
        (self.ms / "part2.md").write_text("# Part Two\n\nSo $a = b^2$ holds.\n")
        doc, out = self.to_doc()
        self.assertIn(("NORMAL_TEXT", "So $a = b^2$ holds."),
                      self.google.paragraphs(doc, "Part Two"))
        self.assertIn("not kept in the Doc: 1 × equation (shown as its TeX)", out)

    def test_the_throwaway_import_is_gone_afterwards(self):
        doc, _ = self.to_doc()
        self.assertEqual([i for i, d in self.google.docs.items() if d["tabs"]], [doc])

    # -- titles

    def test_a_tab_is_named_by_the_files_own_words(self):
        for text, title in (
                ("# **Preface:** *The* Hammer[^1]\n\nx", "Preface: The Hammer"),
                ("# Part I {#one}\n", "Part I"),
                ("# See [this](http://x.example) snake_case\n", "See this snake_case"),
                ("No heading, only *these* words.\n\nMore.", "No heading, only these words."),
                ("![](a.png)\n\n***\n\nWords at last\n", "Words at last")):
            self.assertEqual(export.page_title(text), title)
        long = export.page_title("word " * 60)
        self.assertLessEqual(len(long), 101)
        self.assertTrue(long.endswith("word…"))

    def test_the_contents_can_name_a_tab_whose_first_heading_does_not(self):
        path = self.ms / "toc.toml"
        path.write_text(path.read_text().replace(
            'file = "wood.md"\n', 'file = "wood.md"\ntab_title = "The Trees"\n'))
        doc, _ = self.to_doc("--chapters", "part1")
        self.assertEqual(self.google.outline(doc)[:2],
                         [(0, "Part One"), (1, "The Trees")])
        self.assertEqual(self.google.paragraphs(doc, "The Trees")[0],
                         ("HEADING_1", "The Wood"))       # the text is as written

    def test_each_further_chapter_in_a_tab_starts_a_page(self):
        (self.ms / "part2.md").write_text(
            "Someone\n\n# One\n\na\n\n# Two\n\nb\n\n## Under\n\nc\n\n# Three\n\nd\n")
        doc, _ = self.to_doc("--chapters", "part2,preface")
        body = doc_tabs.flat_tabs(self.google.render(doc))[1]["body"]["body"]
        self.assertEqual([
            "".join(e.get("textRun", {}).get("content", "")
                    for e in c["paragraph"]["elements"]).strip()
            for c in body["content"] if c.get("paragraph", {}).get(
                "paragraphStyle", {}).get("pageBreakBefore")], ["Two", "Three"])

    def test_the_docs_name_is_for_its_readers(self):
        doc, _ = self.to_doc("--chapters", "title,preface", "--watermark", MARK)
        self.assertEqual(self.google.docs[doc]["name"], f"Little - {MARK}")
        self.to_doc("--chapters", "title,preface", "--watermark", MARK,
                    "--doc-name", "Little, the opening (for Ann)")
        again, _ = self.to_doc("--chapters", "title,preface", "--watermark", MARK)
        self.assertEqual(again, doc)
        self.assertEqual(self.google.docs[doc]["name"], "Little, the opening (for Ann)")
        self.assertIn("--doc-name goes with", self.cli(
            "export", "docx", "--doc-name", "x", code=1))

    # -- pages the book does not have

    def test_a_page_goes_where_it_is_asked_to(self):
        for spec, want in (
                ("_drafts/note.md", ["A Note to Readers", "The Little Book",
                                     "Preface: Why", "Part One"]),
                ("_drafts/note.md:after=title", ["The Little Book", "A Note to Readers",
                                                 "Preface: Why", "Part One"]),
                ("_drafts/note:before=part1.md", ["The Little Book", "Preface: Why",
                                                  "A Note to Readers", "Part One"]),
                ("_drafts/note.md:for=preface", ["The Little Book", "A Note to Readers",
                                                 "Part One"]),
                ("_drafts/note.md:after=part1", ["The Little Book", "Preface: Why",
                                                 "Part One", "A Note to Readers"])):
            with self.subTest(spec):
                self.google.docs.clear()
                doc, _ = self.to_doc("--chapters", "title,preface,part1", "--page", spec)
                outline = self.google.outline(doc)
                self.assertEqual([t for d, t in outline if d == 0], want)
                self.assertEqual([t for d, t in outline if d == 1],
                                 ["The Wood", "The Lake"])
                self.assertEqual(self.google.paragraphs(doc, "A Note to Readers")[-1][1],
                                 "Thank you.[note]")

    def test_a_page_beside_or_for_a_nested_file(self):
        doc, _ = self.to_doc("--chapters", "part1", "--page", "_drafts/note.md:for=lake")
        self.assertEqual(self.google.outline(doc), [
            (0, "Part One"), (1, "The Wood"), (1, "A Note to Readers"),
            (2, "The Boat"), (2, "The Oar")])

    def test_a_page_is_in_the_other_formats_too_under_its_own_name(self):
        self.cli("export", "md")
        plain = (self.ms / "_exports" / "Little.md").read_text()
        self.cli("export", "md", "--page", "_drafts/note.md:after=title")
        self.assertEqual((self.ms / "_exports" / "Little.md").read_text(), plain)
        text = (self.ms / "_exports" / "Little - with note.md").read_text()
        self.assertLess(text.index("By Someone"), text.index("Thank you."))
        self.assertLess(text.index("Thank you."), text.index("Preface"))

    def test_a_page_that_cannot_be_placed_says_so(self):
        for argv, words in (
                (["--page", "_drafts/note.md:near=title"], "write PATH"),
                (["--page", "_drafts/absent.md"], "no such markdown file"),
                (["--page", "../../outside.md"], "no such markdown file"),
                (["--page", "wood.md"], "already has it"),
                (["--chapters", "title", "--page", "_drafts/note.md:after=lake"],
                 "'lake.md' is not in this export"),
                (["--file", "wood.md", "--page", "_drafts/note.md"],
                 "--file builds one file on its own")):
            with self.subTest(argv):
                self.assertIn(words, self.cli("export", "md", *argv, code=1))

    # -- the page marks

    def test_marks_come_from_the_template(self):
        self.template(8)
        doc, out = self.to_doc("--watermark", MARK)
        for _, title in self.google.outline(doc):
            self.assertEqual(self.google.footer(doc, title), f"{MARK}   Page #")
            (picture,) = self.google.marks(doc, title)
            self.assertNotIn("mark.png", picture)    # this reader's
        self.assertNotIn("warning", out)
        self.assertNotIn("CONFIDENTIAL", json.dumps(self.google.render(doc)))

    def test_the_templates_unused_tabs_do_not_reach_the_reader(self):
        self.template(8)
        doc, _ = self.to_doc("--watermark", MARK, "--chapters", "title,preface")
        self.assertEqual(self.google.outline(doc),
                         [(0, "The Little Book"), (0, "Preface: Why")])

    def test_without_a_template_the_footer_has_the_words_and_the_rest_is_said(self):
        doc, out = self.to_doc("--watermark", MARK)
        for _, title in self.google.outline(doc):
            self.assertEqual(self.google.footer(doc, title), MARK)
        self.assertIn("no page number on 8 of 8 tabs", out)
        self.assertIn("no diagonal watermark on 8 of 8 tabs", out)
        self.assertIn("doc-template", out)

    def test_a_tab_the_template_lacks_is_named(self):
        self.template(2)
        doc, out = self.to_doc("--watermark", MARK, "--chapters", "title,preface,part2")
        self.assertIn("no page number on 1 of 3 tabs (Part Two)", out)
        self.assertEqual(self.google.footer(doc, "Part Two"), MARK)

    def test_an_export_without_a_watermark_has_no_marks(self):
        self.template(8)
        doc, out = self.to_doc()
        for tab in self.google.docs[doc]["tabs"]:
            self.assertEqual((tab.part_of("header"), tab.part_of("footer")),
                             (None, None))

    def test_the_template_is_made_once_then_counted(self):
        out = self.cli("export", "doc-template")
        self.assertIn("Made: https://docs.google.com/document/d/", out)
        self.assertIn("tabs ready: 1", out)
        n = len(self.google.docs)
        self.assertIn("tabs ready: 1", self.cli("export", "doc-template"))
        self.assertEqual(len(self.google.docs), n)

    def test_doctor_says_whether_the_mark_can_be_drawn(self):
        self.assertTrue(doc_tabs.doctor_check()["ok"])
        from unittest import mock
        with mock.patch("importlib.util.find_spec", return_value=None):
            check = doc_tabs.doctor_check()
        self.assertEqual((check["ok"], check["fix"]), (False, "pip install pillow"))

    def test_the_diagonal_is_whole(self):
        from PIL import Image

        from authorlm import docx_style
        for n, text in enumerate((MARK, "CONFIDENTIAL", "word " * 30, "x" * 90,
                                  "Confidential beta copy for A Very Long Name "
                                  "Indeed · © 2026 Someone · not for sharing")):
            png = self.tmp / f"{n}.png"
            docx_style.draw_watermark(text.strip(), png)
            picture = Image.open(png)
            left, top, right, bottom = picture.getbbox()
            self.assertGreater(min(left, top), 0, text)
            self.assertLess(max(right, bottom), picture.width, text)

    # -- again, into the same Doc

    def test_a_re_export_keeps_the_doc_and_doubles_nothing(self):
        self.template(8)
        first, _ = self.to_doc("--watermark", MARK)
        before = self.google.render(first)
        ids = [t.id for t in self.google.docs[first]["tabs"]]
        second, out = self.to_doc("--watermark", MARK)
        self.assertEqual(second, first)
        self.assertRegex(out, rf"(?m)^Replaced on Drive: \S+/{first}/edit$")
        self.assertEqual([t.id for t in self.google.docs[first]["tabs"]], ids)
        for _, title in self.google.outline(first):
            self.assertEqual(self.google.footer(first, title), f"{MARK}   Page #")

        def words(doc):
            return [doc_tabs.shown_text(t["body"]) for t in doc_tabs.flat_tabs(doc)]
        self.assertEqual(words(self.google.render(first)), words(before))

    def test_a_re_export_follows_the_manuscript(self):
        doc, _ = self.to_doc()
        lake = self.google.tab(doc, "The Lake").id
        (self.ms / "toc.toml").write_text(toc(
            ["lake.md", "title.md", "new.md"],
            {"title.md": "lake.md", "new.md": "lake.md"}), encoding="utf-8")
        for name in FILES:
            if name not in ("title.md", "lake.md"):
                (self.ms / name).unlink()
        (self.ms / "new.md").write_text("# New\n\nFresh words.\n")
        (self.ms / "lake.md").write_text("# The Sea\n\nBigger.\n")
        again, _ = self.to_doc()
        self.assertEqual(again, doc)
        self.assertEqual(self.google.outline(doc), [
            (0, "The Sea"), (1, "The Little Book"), (1, "New")])
        self.assertEqual(self.google.tab(doc, "The Sea").id, lake)   # its tab link holds
        self.assertEqual(self.google.paragraphs(doc, "The Sea"), [
            ("HEADING_1", "The Sea"), ("NORMAL_TEXT", "Bigger.")])

    def test_a_doc_exported_as_one_tab_gets_its_tabs_in_place(self):
        old = self.google.new_id("doc")
        tab = Tab("t.0")
        self.google.docs[old] = {"name": "Little", "comments": [], "mime": "",
                                 "tabs": [tab]}
        self.google.update(old, [{"insertText": {
            "location": {"tabId": "t.0", "index": 1}, "text": "The whole old book"}}])
        self.to_doc("--drive-id", old)
        self.assertEqual(len(self.google.outline(old)), 8)
        self.assertNotIn("whole old book", json.dumps(self.google.render(old)))
        self.assertEqual([t for t in self.google.outline(old)][0], (0, "The Little Book"))

    def test_a_doc_deleted_or_binned_on_drive_is_made_again(self):
        for lose in (lambda doc: self.google.docs[doc].update(trashed=True),
                     lambda doc: self.google.docs.pop(doc)):
            doc, _ = self.to_doc()
            lose(doc)
            again, out = self.to_doc()
            self.assertNotEqual(again, doc)
            self.assertIn("Uploaded on Drive", out)
            self.assertEqual(len(self.google.outline(again)), 8)

    def test_a_run_that_broke_off_is_finished_in_the_same_doc(self):
        real, count = self.google.update, [0]

        def breaks(doc_id, requests):
            count[0] += 1
            if count[0] == 6:
                raise RuntimeError("the line dropped")
            return real(doc_id, requests)
        self.google.update = breaks
        doc, out = self.to_doc(code=1)
        self.assertIn("the line dropped", out)
        self.google.update = real
        again, _ = self.to_doc()
        self.assertEqual(again, doc)
        self.assertEqual(len(self.google.outline(doc)), 8)
        self.assertEqual(self.google.paragraphs(doc, "Part Two")[-1][1], "Later.")

    def test_a_tab_that_does_not_match_is_not_passed_over(self):
        real = self.google.update

        def garbles(doc_id, requests):
            return real(doc_id, json.loads(json.dumps(requests).replace(
                '"text": "bold"', '"text": "bald"')))
        self.google.update = garbles
        _, out = self.to_doc(code=1)
        self.assertIn("the tab 'Preface: Why' does not match the export at "
                      "paragraph 2", out)

    # -- readers' comments

    def test_comments_stop_a_replacement_until_told_otherwise(self):
        doc, _ = self.to_doc()
        self.google.docs[doc]["comments"] = ["c1", "c2", "c3"]
        before, calls = self.google.render(doc), len(self.google.log)
        (self.ms / "title.md").write_text("# Changed\n")
        for argv in ([], ["--publishing-format", "shunn", "--drive-id", doc],
                     ["--file", "wood.md", "--drive-id", doc]):
            with self.subTest(argv):
                _, out = self.to_doc(*argv, code=1)
                self.assertIn("3 comments from its readers", out)
                self.assertIn(doc, out)
                self.assertIn("--force", out)
                self.assertEqual(self.google.render(doc), before)
        self.assertEqual(len(self.google.log), calls)
        _, out = self.to_doc("--force")
        self.assertIn("replaced a Doc with 3 comments (--force)", out)
        self.assertEqual(self.google.outline(doc)[0], (0, "Changed"))

    def test_a_suggested_edit_stops_it_too(self):
        doc, _ = self.to_doc()
        render = self.google.render

        def with_suggestion(doc_id):
            got = render(doc_id)
            body = got["tabs"][1]["documentTab"]["body"]["content"]
            body[-1]["paragraph"]["elements"][0]["textRun"][
                "suggestedInsertionIds"] = ["s1"]
            return got
        self.google.render = with_suggestion
        _, out = self.to_doc(code=1)
        self.assertIn("1 suggestion from its readers", out)

    def test_force_is_for_google_docs_only(self):
        self.assertIn("--force goes with --upload --as-doc",
                      self.cli("export", "docx", "--force", code=1))

    # -- what stays one tab

    def test_one_file_is_one_tab_made_by_googles_own_import(self):
        for argv, title in ((["--file", "wood.md"], "The Wood"),
                            (["--file", "_drafts/note.md"], "A Note to Readers")):
            with self.subTest(argv):
                self.google.docs.clear()
                doc, _ = self.to_doc(*argv, "--watermark", MARK)
                self.assertEqual(self.google.outline(doc), [(0, title)])
                self.assertIn(MARK, self.google.footer(doc, title))
                self.assertEqual([c[0] for c in self.google.log[-2:]].count("delete"), 0)

    def test_a_publishing_format_is_one_tab(self):
        doc, out = self.to_doc("--publishing-format", "shunn")
        self.assertEqual(len(self.google.outline(doc)), 1)
        self.assertIn("one tab", out)

    # -- everything that is not a Google Doc

    def test_the_word_file_is_the_same_with_and_without_the_doc(self):
        import zipfile

        def parts():
            (path,) = (self.ms / "_exports").glob("*.docx")
            with zipfile.ZipFile(path) as z:
                return {n: z.read(n) for n in z.namelist() if n != "docProps/core.xml"}
        self.cli("export", "docx", "--watermark", MARK)
        plain = parts()
        self.to_doc("--watermark", MARK)
        self.assertEqual(parts(), plain)
        self.assertNotIn(export.PAGE_MARK.encode(), plain["word/document.xml"])

    def test_a_docx_upload_never_touches_the_docs_api(self):
        gdocs.get_docs_service = lambda *a, **k: self.fail("no Docs service here")
        self.cli("export", "docx", "--upload")
        self.cli("export", "docx", "--upload")
        self.assertEqual([c[0] for c in self.google.log], ["create", "create", "update"])

    def test_the_pages_joined_are_the_markdown_export(self):
        db = api.open_db(str(self.ws))
        manuscript = api.get_manuscript(db)
        for fmt, semantic in (("md", False), ("epub", True)):
            pages, order, warnings = export.publish_pages(
                manuscript, "images", None, semantic, fmt)
            self.assertEqual(export.publish_markdown(
                manuscript, "images", None, semantic, fmt),
                ("\n\n".join(p.text for p in pages) + "\n", order, warnings))


if __name__ == "__main__":
    unittest.main()
