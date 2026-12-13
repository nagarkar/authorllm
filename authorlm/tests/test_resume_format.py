"""The `resume` publishing format, and a manuscript's own format
(export setting `publishing_format`): the stylesheet's values reach the
Word file, the print PDF's preamble and a Google Doc tab; the manuscript's
exports use it without the flag and keep their plain names.

Hermetic: a scratch workspace, pandoc locally, no network, no model.
Run: python3 tests/test_resume_format.py
"""
from __future__ import annotations

import copy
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

from authorlm import docx_style, export, gdocs, publishing_format as pubfmt, tab_format  # noqa: E402
from test_export_docx_format import check, run  # noqa: E402

RESUME = """# Ada Q. Writer

Town · ada@example.com

## Experience

### Engineer, Example Co.

A line about the role.

- Built the first thing.
- Built the second thing.
    - A detail under it.

## Education

### Example University
"""


def part(styles: str, sid: str) -> str:
    s = styles[styles.index(f'w:styleId="{sid}"'):]
    return s[:s.index("</w:style>")]


def google_tab() -> dict:
    """A tab as Google hands it back after a push: its own defaults."""
    def para(start, end, named, bullet=None):
        p = {"paragraphStyle": {"namedStyleType": named}}
        if bullet is not None:
            p["bullet"] = {"listId": "l1", "nestingLevel": bullet}
            p["paragraphStyle"].update(
                indentStart={"magnitude": 36 * (bullet + 1), "unit": "PT"},
                indentFirstLine={"magnitude": 18 + 36 * bullet, "unit": "PT"})
        return {"startIndex": start, "endIndex": end, "paragraph": p}

    return {
        "documentStyle": {
            "pageSize": {"width": {"magnitude": 612, "unit": "PT"},
                         "height": {"magnitude": 792, "unit": "PT"}},
            **{f"margin{s}": {"magnitude": 72, "unit": "PT"}
               for s in ("Top", "Bottom", "Left", "Right")}},
        "namedStyles": {"styles": [
            {"namedStyleType": "NORMAL_TEXT",
             "textStyle": {"fontSize": {"magnitude": 11, "unit": "PT"},
                           "weightedFontFamily": {"fontFamily": "Arial"}},
             "paragraphStyle": {"lineSpacing": 115}},
            {"namedStyleType": "HEADING_1",
             "textStyle": {"fontSize": {"magnitude": 20, "unit": "PT"}},
             "paragraphStyle": {"spaceAbove": {"magnitude": 20, "unit": "PT"},
                                "spaceBelow": {"magnitude": 6, "unit": "PT"}}}]},
        "body": {"content": [para(1, 10, "HEADING_1"),
                             para(10, 20, "NORMAL_TEXT"),
                             para(20, 30, "NORMAL_TEXT", 0),
                             para(30, 40, "NORMAL_TEXT", 0),
                             para(40, 50, "NORMAL_TEXT", 1)]}}


def obey(tab: dict, requests: list[dict]) -> dict:
    """What the tab reads back as once Google has taken `requests`."""
    tab = copy.deepcopy(tab)
    for request in requests:
        (kind, v), = request.items()
        if kind == "updateDocumentStyle":
            tab["documentStyle"].update(v["documentStyle"])
        elif kind == "updateNamedStyle":
            new = v["namedStyle"]
            styles = tab["namedStyles"]["styles"]
            old = next((s for s in styles
                        if s["namedStyleType"] == new["namedStyleType"]), None)
            if old is None:
                old = {"namedStyleType": new["namedStyleType"],
                       "textStyle": {}, "paragraphStyle": {}}
                styles.append(old)
            old["textStyle"].update(new["textStyle"])
            old["paragraphStyle"].update(new["paragraphStyle"])
        else:
            for item in tab["body"]["content"]:
                if v["range"]["startIndex"] <= item["startIndex"] \
                        and item["endIndex"] <= v["range"]["endIndex"]:
                    item["paragraph"]["paragraphStyle"].update(v["paragraphStyle"])
    return tab


def main() -> int:
    print("the stylesheet")
    sheet = pubfmt.load("resume")
    check("resume is listed and doctor is content",
          "resume" in pubfmt.names() and pubfmt.doctor_check()["ok"])
    check("margins by side", pubfmt.margins(sheet) == {
        "top": 0.5, "bottom": 0.5, "left": 0.6, "right": 0.6})
    check("a sheet with one margin gives it to every side",
          pubfmt.margins(pubfmt.load("shunn")) == dict.fromkeys(
              ("top", "bottom", "left", "right"), 1.0))
    check("Word page in twips", pubfmt.docx_page(sheet) == {
        "margins": {"top": 720, "bottom": 720, "left": 864, "right": 864},
        "page": (12240, 15840), "no_page_numbers": True})

    print("the print PDF's preamble")
    tex = pubfmt.latex_header(sheet, "", "")
    args = pubfmt.pdf_variables(sheet)
    check("body 9.5 pt on single leading", "\\fontsize{9.5}{11.4}" in tex, tex)
    check("name 16, sections 11.5, roles 10.5",
          all(f"\\fontsize{{{n}}}" in tex for n in ("16", "11.5", "10.5")), tex)
    check("headings 4 pt before, 1.5 pt after",
          tex.count("{0pt}{4pt}{1.5pt}") == 3, tex)
    check("paragraphs and list items 1.5 pt after, none before",
          "\\setlength{\\parskip}{1.5pt}" in tex and "itemsep=1.5pt" in tex
          and "topsep=0pt" in tex, tex)
    check("list text a quarter inch in", "leftmargin=0.25in" in tex, tex)
    check("no page break between files, no page number",
          "\\renewcommand{\\AuthorLMEssayBreak}{}" in tex
          and "\\pagestyle{empty}" in tex, tex)
    check("Letter with the four margins",
          "geometry=top=0.5in,bottom=0.5in,left=0.6in,right=0.6in" in args
          and "papersize=letter" in args, args)
    check("no word broken at a line end", "\\hyphenpenalty=10000" in tex
          and "\\frenchspacing" in tex, tex)
    shunn = pubfmt.load("shunn")
    check("a double-spaced format's spacing is applied once: by linestretch, "
          "with no leading of its own in the preamble",
          "\\fontsize" not in pubfmt.latex_header(shunn, "", "")
          and "linestretch=2" in pubfmt.pdf_variables(shunn))
    check("a size the class does not know is not passed to it",
          not any(a.startswith("fontsize=") for a in args), args)

    print("Word: an empty section element")
    with tempfile.TemporaryDirectory() as d:
        bare = Path(d) / "bare.docx"
        with zipfile.ZipFile(bare, "w") as z:
            z.writestr("[Content_Types].xml", "<Types/>")
            z.writestr("word/document.xml",
                       "<w:document><w:body><w:p/><w:sectPr/></w:body>"
                       "</w:document>")
        docx_style.apply(bare, layout=pubfmt.docx_page(sheet))
        with zipfile.ZipFile(bare) as z:
            xml = z.read("word/document.xml").decode()
        inside = xml[xml.index("<w:sectPr"):xml.index("</w:sectPr>")]
        check("page size and margins land inside it",
              "<w:pgSz " in inside and "<w:pgMar " in inside
              and "<w:sectPr/>" not in xml, xml)

    print("a Google Doc tab")
    style = pubfmt.doc_tab_style(sheet)
    tab = google_tab()
    sent = tab_format.requests(tab, "t1", style)
    by = {}
    for r in sent:
        (kind, v), = r.items()
        by.setdefault(kind, []).append(v)
    page = by["updateDocumentStyle"][0]["documentStyle"]
    check("margins 0.5 and 0.6 inch; Letter is left as it is",
          page == {"marginTop": {"magnitude": 36.0, "unit": "PT"},
                   "marginBottom": {"magnitude": 36.0, "unit": "PT"},
                   "marginLeft": {"magnitude": 43.2, "unit": "PT"},
                   "marginRight": {"magnitude": 43.2, "unit": "PT"}}
          or all(abs(page[k]["magnitude"] - m) < 0.01 for k, m in (
              ("marginTop", 36), ("marginBottom", 36),
              ("marginLeft", 43.2), ("marginRight", 43.2)))
          and "pageSize" not in page, page)
    named = {v["namedStyle"]["namedStyleType"]: v["namedStyle"]
             for v in by["updateNamedStyle"]}
    check("body Calibri 9.5, single, 1.5 pt after",
          named["NORMAL_TEXT"]["textStyle"] == {
              "weightedFontFamily": {"fontFamily": "Calibri", "weight": 400},
              "fontSize": {"magnitude": 9.5, "unit": "PT"}}
          and named["NORMAL_TEXT"]["paragraphStyle"] == {
              "lineSpacing": 100,
              "spaceBelow": {"magnitude": 1.5, "unit": "PT"}},
          named["NORMAL_TEXT"])
    check("name 16, section 11.5, role 10.5, bold, 4 pt before",
          [named[f"HEADING_{n}"]["textStyle"]["fontSize"]["magnitude"]
           for n in (1, 2, 3)] == [16, 11.5, 10.5]
          and all(named[f"HEADING_{n}"]["textStyle"]["bold"]
                  and named[f"HEADING_{n}"]["paragraphStyle"]["spaceAbove"]
                  == {"magnitude": 4, "unit": "PT"} for n in (1, 2, 3)), named)
    check("every field written is named in the request's mask",
          all(set(v["fields"].split(",")) == {
              "namedStyleType",
              *(f"textStyle.{k}" for k in v["namedStyle"]["textStyle"]),
              *(f"paragraphStyle.{k}" for k in v["namedStyle"]["paragraphStyle"])}
              for v in by["updateNamedStyle"]))
    paras = by["updateParagraphStyle"]
    check("the heading's own spacing, then the list items by level",
          [(v["range"]["startIndex"], v["range"]["endIndex"]) for v in paras]
          == [(1, 10), (20, 40), (40, 50)], paras)
    check("list text 0.25 inch in, 0.5 inch one level down",
          paras[1]["paragraphStyle"]["indentStart"]["magnitude"] == 18
          and paras[2]["paragraphStyle"]["indentStart"]["magnitude"] == 36
          and paras[1]["paragraphStyle"]["indentFirstLine"]["magnitude"] == 5,
          paras)
    check("a tab already in the format is asked for nothing",
          tab_format.requests(obey(tab, sent), "t1", style) == [])

    print("the manuscript's own format")
    tmp = Path(tempfile.mkdtemp())
    try:
        ws, ms = tmp / "ws", tmp / "ws" / "Resumes"
        ms.mkdir(parents=True)
        (ms / "ada.md").write_text(RESUME, encoding="utf-8")
        (ms / "toc.toml").write_text('[[chapter]]\nfile = "ada.md"\n', encoding="utf-8")
        w = ["--workspace", str(ws)]
        run(w + ["init", "--name", "Resumes", "--path", str(ms), "--extraction", "off"])
        code, out = run(w + ["export", "set", "publishing_format", "nosuch"])
        check("an unknown format is not stored", code != 0 and "resume" in out, out)
        code, out = run(w + ["export", "set", "publishing_format", "resume"])
        check("the setting is stored", code == 0 and export.load_settings(
            {"path": str(ms)})["publishing_format"] == "resume", out)
        spacing = gdocs.doc_spacing({"path": str(ms)})
        check("doc push spaces the body by it and carries the tab's format",
              (spacing["line_spacing"], spacing["space_above"],
               spacing["space_below"]) == (100, 0, 1.5)
              and spacing["format"] == style, spacing)
        check("a manuscript without the setting keeps the standard spacing",
              gdocs.doc_spacing({"path": str(tmp)}) == gdocs.DOC_SPACING)

        if shutil.which("pandoc") is None:
            print("SKIP: pandoc not installed")
            return 0
        print("Word, without the flag")
        code, out = run(w + ["export", "docx", "--file", "ada.md"])
        docx = ms / "_exports" / "ada.docx"
        check("the export keeps its plain name", code == 0 and docx.is_file(), out)
        with zipfile.ZipFile(docx) as z:
            styles = z.read("word/styles.xml").decode()
            doc = z.read("word/document.xml").decode()
            numbering = z.read("word/numbering.xml").decode()
        check("Letter, 0.5 inch top and bottom, 0.6 inch sides",
              '<w:pgSz w:w="12240" w:h="15840"/>' in doc
              and 'w:top="720" w:right="864" w:bottom="720" w:left="864"' in doc,
              doc[doc.rindex("<w:sectPr"):])
        check("Calibri 9.5, single spaced",
              'w:ascii="Calibri"' in styles and '<w:sz w:val="19"/>' in styles
              and 'w:line="240"' in styles)
        check("name 16, sections 11.5, roles 10.5",
              '<w:sz w:val="32"/>' in part(styles, "Heading1")
              and '<w:sz w:val="23"/>' in part(styles, "Heading2")
              and '<w:sz w:val="21"/>' in part(styles, "Heading3"))
        for sid in ("Heading1", "Heading2", "Heading3"):
            check(f"{sid}: 4 pt before, 1.5 pt after",
                  'w:before="80" w:after="30"' in part(styles, sid),
                  part(styles, sid))
        check("headings are bold and black",
              all("<w:b/>" in part(styles, sid)
                  and "<w:color " not in part(styles, sid)
                  for sid in ("Heading1", "Heading2", "Heading3")))
        check("the name is not pushed to a new page or centered",
              "pageBreakBefore" not in part(styles, "Heading1")
              and "w:jc" not in part(styles, "Heading1"), part(styles, "Heading1"))
        for sid in ("BodyText", "Compact"):  # FirstParagraph is based on BodyText
            check(f"{sid}: 1.5 pt after, none before",
                  re.search(r'<w:spacing w:before="0" w:after="30"',
                            part(styles, sid)) is not None, part(styles, sid))
        check("no first-line indent", 'w:firstLine="0"' in part(styles, "BodyText"))
        check("list text 0.25 inch in, 0.5 inch one level down",
              'w:ilvl="0"' in numbering
              and re.search(r'w:ilvl="0".*?<w:ind w:left="360" w:hanging="260"/>',
                            numbering, re.S) is not None
              and re.search(r'w:ilvl="1".*?<w:ind w:left="720" w:hanging="260"/>',
                            numbering, re.S) is not None)
        code, out = run(w + ["export", "docx", "--file", "ada.md",
                             "--publishing-format", "chicago"])
        check("a format named on the line wins and names its file",
              code == 0 and (ms / "_exports" / "ada - chicago.docx").is_file(), out)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("ALL CHECKS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
