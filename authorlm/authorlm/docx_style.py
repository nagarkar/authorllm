"""Post-processing for a pandoc .docx: a review watermark and manuscript
formatting (nagarkar/authorllm#469).

`export docx --watermark TEXT` adds a header part holding a VML text-path
shape (faint, diagonal, behind every page, as Word stores its own
watermarks) and a footer part with the same text beside a PAGE field.
`export docx|pdf|epub --publishing-format NAME` (publishing_format) adds
margins, a running header and a title page through `apply(layout=…)`.
`export docx --format "font=…; size=…; line-spacing=…; h1=…; h2=…; h3=…"`
rewrites styles.xml: body font and size, line spacing (footnotes stay
single), heading sizes (a level not named keeps pandoc's),
chapters (Heading 1 / Title) on a new page, a first-line indent on body
paragraphs. Neither flag given: the docx is never opened, so output is
exactly pandoc's.
"""
from __future__ import annotations

import re
import zipfile
from pathlib import Path
from xml.sax.saxutils import escape, quoteattr

HEADING_KEYS = ("h1", "h2", "h3")
FORMAT_KEYS = (("font", "size", "line-spacing") + HEADING_KEYS
               + ("first-line-indent", "paragraph-space"))
ZERO_OK = ("first-line-indent", "paragraph-space")


def parse_format(spec: str) -> dict:
    """Parse "font=Times New Roman; size=12; line-spacing=2" into
    {"font": str, "size": float, "line-spacing": float, "h1": float, …}
    (sizes in points), "first-line-indent" (inches, 0.5 when not named) and
    "paragraph-space" (points after a body paragraph, 0 when not named;
    lists keep their own indent, their items sit tight, and the last one
    has the same space after it). Unknown keys and
    bad numbers raise ValueError naming the problem."""
    result: dict = {}
    for part in (spec or "").split(";"):
        part = part.strip()
        if not part:
            continue
        if "=" not in part:
            raise ValueError(f"--format: '{part}' is not key=value")
        key, value = (s.strip() for s in part.split("=", 1))
        key = key.lower()
        if key not in FORMAT_KEYS:
            raise ValueError(f"--format: unknown key '{key}' — one of "
                             + ", ".join(FORMAT_KEYS))
        if not value:
            raise ValueError(f"--format: '{key}' has no value")
        if key == "font":
            result[key] = value
            continue
        try:
            number = float(value)
        except ValueError:
            raise ValueError(f"--format: {key} must be a number, "
                             f"got '{value}'") from None
        if number < 0 or (number == 0 and key not in ZERO_OK):
            raise ValueError(f"--format: {key} must be positive"
                             + (" or 0" if key in ZERO_OK else ""))
        result[key] = number
    if not result:
        raise ValueError("--format: no options given — keys are "
                         + ", ".join(FORMAT_KEYS))
    return result


def _ppr_insert(block: str, xml: str) -> str:
    if "<w:pPr>" in block:
        return block.replace("<w:pPr>", "<w:pPr>" + xml, 1)
    if "<w:pPr/>" in block:
        return block.replace("<w:pPr/>", f"<w:pPr>{xml}</w:pPr>", 1)
    return re.sub(r"(<w:name [^>]*/>)", lambda m: m.group(1)
                  + f"<w:pPr>{xml}</w:pPr>", block, count=1)


def _fonts(font: str) -> str:
    f = quoteattr(font)
    return f"<w:rFonts w:ascii={f} w:hAnsi={f} w:eastAsia={f} w:cs={f}/>"


def format_styles(styles: str, fmt: dict) -> str:
    font, size, spacing = (fmt.get("font"), fmt.get("size"),
                           fmt.get("line-spacing"))
    half = str(round(size * 2)) if size else None
    # Set by a publishing format (publishing_format.docx_layout), never by
    # --format: the indent and the chapter drop in twips, the notes'
    # line spacing, and ragged right.
    indent = str(round(1440 * fmt["first-line-indent"])
                 if "first-line-indent" in fmt else fmt.get("indent", 720))
    gap = fmt.get("paragraph-space")
    drop = str(fmt.get("drop", 2880))
    note_line = str(round(240 * fmt.get("footnote-spacing", 1)))
    ragged = fmt.get("align") == "left"
    plain_headings = bool(fmt.get("plain-headings"))
    line = str(round(240 * spacing)) if spacing else None
    line_xml = (f'w:line="{line}" w:lineRule="auto"' if line else "")
    # From a publishing format: space after every paragraph, list item
    # and heading, space before a heading (points), and `continuous`
    # (a first-level heading is set like any other: no new page, no drop).
    after = str(round(20 * fmt.get("space-after", 0)))
    head_before = str(round(20 * fmt["heading-space-before"])
                      if "heading-space-before" in fmt else 240)
    continuous = bool(fmt.get("continuous"))

    if font:
        styles = re.sub(r"<w:rFonts [^>]*/>", _fonts(font), styles)
    rpr = (_fonts(font) if font else "") + (
        f'<w:sz w:val="{half}"/><w:szCs w:val="{half}"/>' if half else "")
    ppr = f'<w:spacing w:after="{after}" {line_xml}/>' if line else ""
    defaults = (f"<w:docDefaults><w:rPrDefault><w:rPr>{rpr}</w:rPr>"
                f"</w:rPrDefault><w:pPrDefault><w:pPr>{ppr}</w:pPr>"
                "</w:pPrDefault></w:docDefaults>")
    if "<w:docDefaults>" in styles:
        styles = re.sub(r"<w:docDefaults>.*?</w:docDefaults>", defaults,
                        styles, flags=re.S)
    else:
        styles = re.sub(r"(<w:styles[^>]*>)", lambda m: m.group(1)
                        + defaults, styles, count=1)

    def fix(match: re.Match) -> str:
        block = match.group(0)
        found = re.search(r'w:styleId="([^"]+)"', block)
        sid = found.group(1) if found else ""
        low = sid.lower()
        if low.startswith("footnote"):
            block = re.sub(r"<w:spacing [^>]*/>", "", block)
            return _ppr_insert(block, '<w:spacing w:after="120" '
                               f'w:line="{note_line}" w:lineRule="auto"/>')
        if sid == "SceneBreak":
            block = re.sub(r"<w:ind [^>]*/>|<w:jc [^>]*/>", "", block)
            block = _ppr_insert(block, '<w:ind w:firstLine="0"/>'
                                '<w:jc w:val="center"/>')
        # A publishing format indents every paragraph, the first after a
        # heading too (Shunn, Chicago); --format alone indents BodyText.
        if sid == "BodyText" or (sid == "FirstParagraph" and "indent" in fmt):
            block = re.sub(r"<w:ind [^>]*/>", "", block)
            block = _ppr_insert(block, f'<w:ind w:firstLine="{indent}"/>')
        if ragged and sid in ("BodyText", "FirstParagraph", "Normal"):
            block = re.sub(r'<w:jc w:val="(both|distribute)"/>', "", block)
        heading = low.startswith("heading") or low == "title"
        if plain_headings and (heading or low in ("subtitle", "author")):
            block = re.sub(r"<w:color [^>]*/>", "", block)
        points = fmt.get("h" + low[-1]) if re.fullmatch(
            r"heading[1-3]", low) else None
        if points:
            sz = str(round(points * 2))
            block = re.sub(r"<w:sz(?:Cs)? [^>]*/>", "", block)
            sizes = f'<w:sz w:val="{sz}"/><w:szCs w:val="{sz}"/>'
            block = (block.replace("</w:rPr>", sizes + "</w:rPr>", 1)
                     if "</w:rPr>" in block else
                     block.replace("</w:style>",
                                   f"<w:rPr>{sizes}</w:rPr></w:style>"))
        if heading and fmt.get("bold-headings") and "<w:b/>" not in block:
            block = re.sub(r"<w:b [^>]*/>|<w:bCs[^>]*/>", "", block)
            bold = "<w:b/><w:bCs/>"
            block = (block.replace("<w:rPr>", "<w:rPr>" + bold, 1)
                     if "<w:rPr>" in block else
                     block.replace("</w:style>",
                                   f"<w:rPr>{bold}</w:rPr></w:style>"))
        if half and not heading:
            block = re.sub(r'<w:sz w:val="\d+"/>', f'<w:sz w:val="{half}"/>',
                           block)
            block = re.sub(r'<w:szCs w:val="\d+"/>',
                           f'<w:szCs w:val="{half}"/>', block)
        if line:
            block = re.sub(
                r"<w:spacing [^>]*/>",
                (f'<w:spacing w:before="{head_before}" w:after="{after}" '
                 f'{line_xml}/>' if heading else
                 f'<w:spacing w:before="0" w:after="{after}" {line_xml}/>'),
                block)
            if heading and "heading-space-before" in fmt \
                    and "<w:spacing " not in block:
                block = _ppr_insert(
                    block, f'<w:spacing w:before="{head_before}" '
                    f'w:after="{after}" {line_xml}/>')
        if gap is not None and sid in ("BodyText", "FirstParagraph"):
            block = re.sub(r"<w:spacing [^>]*/>", "", block)
            block = _ppr_insert(block, '<w:spacing w:before="0" '
                                f'w:after="{round(20 * gap)}" {line_xml}/>')
        if sid in ("Heading1", "Title") and not continuous:
            single = 'w:line="240" w:lineRule="auto"'
            block = re.sub(r"<w:pageBreakBefore[^>]*/>|<w:jc [^>]*/>"
                           r"|<w:spacing [^>]*/>", "", block)
            block = _ppr_insert(
                block, '<w:pageBreakBefore/><w:spacing w:before="' + drop + '" '
                f'w:after="480" {line_xml or single}/>'
                '<w:jc w:val="center"/>')
        return block

    if fmt.get("scene-break") and 'w:styleId="SceneBreak"' not in styles:
        styles = styles.replace("</w:styles>", (
            '<w:style w:type="paragraph" w:customStyle="1" '
            'w:styleId="SceneBreak"><w:name w:val="Scene Break"/>'
            '<w:basedOn w:val="BodyText"/><w:qFormat/></w:style></w:styles>'))
    return re.sub(r"<w:style [^>]*>.*?</w:style>", fix, styles, flags=re.S)


_NS = ('xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
       ' xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/'
       'relationships" xmlns:v="urn:schemas-microsoft-com:vml"'
       ' xmlns:o="urn:schemas-microsoft-com:office:office"'
       ' xmlns:w10="urn:schemas-microsoft-com:office:word"')
_XML = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
_SHAPETYPE = (
    '<v:shapetype id="_x0000_t136" coordsize="21600,21600" o:spt="136" '
    'adj="10800" path="m@7,l@8,m@5,21600l@6,21600e"><v:formulas>'
    '<v:f eqn="sum #0 0 10800"/><v:f eqn="prod #0 2 1"/>'
    '<v:f eqn="sum 21600 0 @1"/><v:f eqn="sum 0 0 @2"/>'
    '<v:f eqn="sum 21600 0 @3"/><v:f eqn="if @0 @3 0"/>'
    '<v:f eqn="if @0 21600 @1"/><v:f eqn="if @0 0 @2"/>'
    '<v:f eqn="if @0 @4 21600"/><v:f eqn="mid @5 @6"/>'
    '<v:f eqn="mid @8 @5"/><v:f eqn="mid @7 @8"/><v:f eqn="mid @6 @7"/>'
    '<v:f eqn="sum @6 0 @5"/></v:formulas><v:path textpathok="t" '
    'o:connecttype="custom" o:connectlocs="@9,0;@10,10800;@11,21600;'
    '@12,10800" o:connectangles="270,180,90,0"/><v:textpath on="t" '
    'fitshape="t"/><v:handles><v:h position="#0,bottomRight" '
    'xrange="6629,14971"/></v:handles><o:lock v:ext="edit" text="t" '
    'shapetype="t"/></v:shapetype>')


def watermark_parts(text: str, font: str = "Times New Roman") -> tuple[str, str]:
    """The header (VML watermark) and footer (text + PAGE field) XML."""
    shape = (
        '<v:shape id="AuthorLMWatermark" o:spid="_x0000_s2049" '
        'type="#_x0000_t136" style="position:absolute;margin-left:0;'
        'margin-top:0;width:468pt;height:78pt;rotation:315;'
        'z-index:-251654144;mso-position-horizontal:center;'
        'mso-position-horizontal-relative:margin;mso-position-vertical:center;'
        'mso-position-vertical-relative:margin" o:allowincell="f" '
        'fillcolor="#ececec" stroked="f"><v:fill opacity=".5"/>'
        f'<v:textpath style="font-family:&quot;{escape(font)}&quot;;font-size:1pt" '
        f'string={quoteattr(text)}/>'
        '<w10:wrap anchorx="margin" anchory="margin"/></v:shape>')
    hdr = (f'{_XML}<w:hdr {_NS}><w:p><w:pPr><w:spacing w:line="240" '
           f'w:lineRule="auto"/></w:pPr><w:r><w:pict>{_SHAPETYPE}{shape}'
           '</w:pict></w:r></w:p></w:hdr>')
    rpr = '<w:rPr><w:sz w:val="18"/></w:rPr>'
    ftr = (f'{_XML}<w:ftr {_NS}><w:p><w:pPr><w:spacing w:line="240" '
           'w:lineRule="auto"/><w:jc w:val="center"/></w:pPr>'
           f'<w:r>{rpr}<w:t xml:space="preserve">{escape(text)}   Page </w:t></w:r>'
           f'<w:r>{rpr}<w:fldChar w:fldCharType="begin"/></w:r>'
           f'<w:r>{rpr}<w:instrText xml:space="preserve"> PAGE </w:instrText></w:r>'
           f'<w:r>{rpr}<w:fldChar w:fldCharType="separate"/></w:r>'
           f'<w:r>{rpr}<w:t>1</w:t></w:r>'
           f'<w:r>{rpr}<w:fldChar w:fldCharType="end"/></w:r></w:p></w:ftr>')
    return hdr, ftr


MARK_PT = 468      # side of the square the mark is drawn in, on a Doc's page


def draw_watermark(text: str, path: Path) -> None:
    """The diagonal mark as a transparent PNG: faint and whole. Long words
    go on up to three lines, broken at their " · " where that is enough.
    Needs Pillow."""
    import textwrap

    from PIL import Image, ImageDraw, ImageFont

    side = 4 * MARK_PT       # four pixels to the point

    def font(size: int):
        for name in ("Times New Roman.ttf", "DejaVuSerif.ttf"):
            try:
                return ImageFont.truetype(name, size)
            except OSError:
                continue
        return ImageFont.load_default(size)

    canvas = Image.new("RGBA", (2 * side, 2 * side), (255, 255, 255, 0))
    draw = ImageDraw.Draw(canvas)

    def spread(block: str) -> float:
        """Side of the square the block needs once turned, at size 100."""
        left, top, right, bottom = draw.multiline_textbbox(
            (0, 0), block, font=font(100), anchor="mm", align="center")
        return (right - left + bottom - top) / 2 ** 0.5

    parts = text.split(" · ")
    if len(text) <= 28 or len(parts) in (2, 3):
        block = "\n".join(parts)
    else:
        wraps = [textwrap.wrap(text, width, break_long_words=False)
                 for width in range(16, len(text) + 1)]
        block = min(("\n".join(w) for w in wraps if len(w) <= 3), key=spread)
    size = min(int(100 * 0.94 * side / spread(block)), 4 * 60)
    draw.multiline_text((side, side), block, font=font(size),
                        fill=(0xee, 0xee, 0xee, 255), anchor="mm", align="center")
    canvas.rotate(45).crop((side // 2, side // 2, side // 2 + side,
                            side // 2 + side)).save(path)


# The schema's order for a section's properties (ECMA-376 CT_SectPr):
# Word reports a file out of order as unreadable.
_SECT_ORDER = ("headerReference", "footerReference", "footnotePr",
               "endnotePr", "type", "pgSz", "pgMar", "paperSrc", "pgBorders",
               "lnNumType", "pgNumType", "cols", "formProt", "vAlign",
               "noEndnote", "titlePg", "textDirection", "bidi", "rtlGutter",
               "docGrid", "printerSettings", "sectPrChange")


def _ordered(inner: str) -> str:
    """A sectPr's children in schema order, duplicates of titlePg dropped."""
    kids = [m.group(0) for m in re.finditer(
        r"<w:(\w+)\b[^>]*?(?:/>|>.*?</w:\1>)", inner, flags=re.S)]
    seen_title = False
    keep = []
    for k in kids:
        name = re.match(r"<w:(\w+)", k).group(1)
        if name == "titlePg":
            if seen_title:
                continue
            seen_title = True
        keep.append(k)
    rank = {n: i for i, n in enumerate(_SECT_ORDER)}
    return "".join(sorted(keep, key=lambda k: rank.get(
        re.match(r"<w:(\w+)", k).group(1), len(rank))))


HEADER_PART = "word/headerAuthorLM.xml"
FOOTER_PART = "word/footerAuthorLM.xml"


def _field_runs(rpr: str) -> str:
    return (f'<w:r>{rpr}<w:fldChar w:fldCharType="begin"/></w:r>'
            f'<w:r>{rpr}<w:instrText xml:space="preserve"> PAGE </w:instrText></w:r>'
            f'<w:r>{rpr}<w:fldChar w:fldCharType="separate"/></w:r>'
            f'<w:r>{rpr}<w:t>1</w:t></w:r>'
            f'<w:r>{rpr}<w:fldChar w:fldCharType="end"/></w:r>')


def running_header_paragraph(before: str, after: str) -> str:
    """A right-aligned header line: text, the PAGE field, text."""
    t = lambda s: (f'<w:r><w:t xml:space="preserve">{escape(s)}</w:t></w:r>'
                   if s else "")
    return ('<w:p><w:pPr><w:spacing w:after="0" w:line="240" '
            'w:lineRule="auto"/><w:jc w:val="right"/></w:pPr>'
            f'{t(before)}{_field_runs("")}{t(after)}</w:p>')


def title_page_xml(page: dict, text_width: int, page_break: bool = True) -> str:
    """The first page a publishing format asks for (publishing_format):
    "shunn" puts the contact block top left and the word count top right,
    then the title and byline centered part way down; "plain" centers the
    title and byline alone. Single-spaced; ends with a page break unless
    the text's first paragraph starts a page itself."""
    single = '<w:spacing w:before="0" w:after="0" w:line="240" w:lineRule="auto"/>'
    noind = '<w:ind w:firstLine="0"/>'
    run = lambda s: f'<w:r><w:t xml:space="preserve">{escape(s)}</w:t></w:r>'
    out = []
    contact = list(page.get("contact") or []) or [page.get("author", "")]
    if page.get("kind") == "shunn":
        words = page.get("words") or 0
        count = f"about {words:,} words" if words else ""
        tab = f'<w:tabs><w:tab w:val="right" w:pos="{text_width}"/></w:tabs>'
        out.append(f'<w:p><w:pPr>{tab}{single}{noind}</w:pPr>{run(contact[0])}'
                   f'<w:r><w:tab/></w:r>{run(count)}</w:p>')
        out += [f'<w:p><w:pPr>{single}{noind}</w:pPr>{run(c)}</w:p>'
                for c in contact[1:]]
        gap = 4320
    else:
        gap = 5040
    title = page.get("title", "")
    title = title.upper() if page.get("kind") == "shunn" else title
    out.append('<w:p><w:pPr><w:spacing w:before="' + str(gap) + '" w:after="0" '
               'w:line="240" w:lineRule="auto"/>' + noind
               + f'<w:jc w:val="center"/></w:pPr>{run(title)}</w:p>')
    if page.get("author"):
        out.append(f'<w:p><w:pPr><w:spacing w:before="240" w:after="0" '
                   f'w:line="240" w:lineRule="auto"/>{noind}<w:jc w:val="center"/>'
                   f'</w:pPr>{run("by " + page["author"])}</w:p>')
    if page_break:  # left out when the text opens on a page-breaking heading
        out.append(f'<w:p><w:pPr>{single}</w:pPr><w:r><w:br w:type="page"/></w:r></w:p>')
    return "".join(out)


def space_after_lists(doc: str, gap: float) -> str:
    """Give the last item of every list the space a body paragraph has
    after it ("paragraph-space"): the items themselves sit tight, and
    without this the text after a list would too."""
    paras = list(re.finditer(r"<w:p(?: [^>]*)?>.*?</w:p>", doc, flags=re.S))
    listed = ["<w:numPr>" in p.group(0) for p in paras]
    out, at = [], 0
    for i, p in enumerate(paras):
        if not listed[i] or (i + 1 < len(paras) and listed[i + 1]):
            continue
        block = re.sub(r"<w:spacing [^>]*/>", "", p.group(0), count=1)
        # CT_PPr's order: spacing comes after numPr.
        block = block.replace("</w:numPr>", "</w:numPr><w:spacing "
                              f'w:after="{round(20 * gap)}"/>', 1)
        out += [doc[at:p.start()], block]
        at = p.end()
    return "".join(out) + doc[at:]


def list_indent(numbering: str, inches: float) -> str:
    """Set every list level's indent in numbering.xml: the text of level
    n sits `inches` × (n + 1) from the margin, its marker hanging before
    it."""
    step = round(1440 * inches)
    hang = min(step, 260)

    def level(match: re.Match) -> str:
        left = step * (int(match.group(1)) + 1)
        ind = f'<w:ind w:left="{left}" w:hanging="{hang}"/>'
        block = match.group(0)
        if "<w:ind " in block:
            return re.sub(r"<w:ind [^>]*/>", ind, block)
        return _ppr_insert(block, ind) if "<w:pPr" in block else \
            block.replace("</w:lvl>", f"<w:pPr>{ind}</w:pPr></w:lvl>")

    return re.sub(r'<w:lvl w:ilvl="(\d+)"[^>]*>.*?</w:lvl>', level,
                  numbering, flags=re.S)


def apply(path: Path, watermark: str | None = None,
          fmt: dict | None = None, layout: dict | None = None) -> None:
    """Rewrite the docx at `path` in place. No-op when all are empty.

    `layout` (from a publishing format) may hold `margin` (twips, all four
    sides) or `margins` (twips, by side), `page` ((width, height) in twips), `header` ((text before, text after) the page number, top
    right, not on the first page) and `title_page` (see title_page_xml)."""
    layout = layout or {}
    if not watermark and not fmt and not layout:
        return
    with zipfile.ZipFile(path) as zin:
        names = zin.namelist()
        files = {n: zin.read(n) for n in names}
    doc = files["word/document.xml"].decode("utf-8")

    if fmt:
        if fmt.get("font"):
            doc = re.sub(r"<w:rFonts [^>]*/>", "", doc)
        if fmt.get("size"):
            doc = re.sub(r'<w:sz w:val="\d+"/>|<w:szCs w:val="\d+"/>', "",
                         doc)
        if fmt.get("paragraph-space"):
            doc = space_after_lists(doc, fmt["paragraph-space"])
        files["word/styles.xml"] = format_styles(
            files["word/styles.xml"].decode("utf-8"), fmt).encode("utf-8")
        if "list-indent" in fmt and "word/numbering.xml" in files:
            files["word/numbering.xml"] = list_indent(
                files["word/numbering.xml"].decode("utf-8"),
                fmt["list-indent"]).encode("utf-8")

    if layout.get("page") or layout.get("margin") or layout.get("margins"):
        # An empty section element is opened, so what is added lands in it.
        doc = re.sub(r"<w:sectPr([^>]*)/>", r"<w:sectPr\1></w:sectPr>", doc)
    if layout.get("page"):
        w, h = layout["page"]
        size = f'<w:pgSz w:w="{int(w)}" w:h="{int(h)}"/>'
        doc = re.sub(r"<w:pgSz [^>]*/>", "", doc)
        doc, n = re.subn(r"(<w:sectPr[^>]*>)", lambda mm: mm.group(1) + size, doc)
        if n == 0:
            doc = doc.replace("</w:body>", f"<w:sectPr>{size}</w:sectPr></w:body>")
    if layout.get("margin") or layout.get("margins"):
        sides = layout.get("margins") or {
            k: int(layout["margin"]) for k in ("top", "right", "bottom", "left")}
        # The header and footer sit inside a margin narrower than theirs.
        edge = min(720, sides["top"] // 2, sides["bottom"] // 2)
        mar = (f'<w:pgMar w:top="{sides["top"]}" w:right="{sides["right"]}" '
               f'w:bottom="{sides["bottom"]}" w:left="{sides["left"]}" '
               f'w:header="{edge}" w:footer="{edge}" w:gutter="0"/>')
        doc = re.sub(r"<w:pgMar [^>]*/>", "", doc)
        doc, n = re.subn(r"(<w:sectPr[^>]*>)", lambda mm: mm.group(1) + mar, doc)
        if n == 0:
            doc = doc.replace("</w:body>", f"<w:sectPr>{mar}</w:sectPr></w:body>")
    if layout.get("title_page"):
        width = 12240 - 2 * int(layout.get("margin") or 1440)
        body = doc.index("<w:body>")
        # pandoc's own title block (the Author line from --metadata author)
        # repeats the title page's byline, on a page of its own: drop it.
        lead = re.compile(r'\s*<w:p\b(?:(?!</w:p>).)*?<w:pStyle w:val="Author"\s*/>.*?</w:p>', re.S)
        while (m := lead.match(doc, body + len("<w:body>"))):
            doc = doc[:m.start()] + doc[m.end():]
        first = re.compile(r"<w:p\b.*?</w:p>", re.S).search(doc, body)
        breaks = not (fmt and first and re.search(
            r'<w:pStyle w:val="(Heading1|Title)"\s*/>', first.group(0)))
        doc = re.sub(r"(<w:body>)", lambda mm: mm.group(1)
                     + title_page_xml(layout["title_page"], width, breaks),
                     doc, count=1)

    header = layout.get("header")
    if watermark or header:
        ref = '<w:headerReference w:type="default" r:id="rIdAuthorLMHdr"/>'
        if watermark:
            ref += '<w:footerReference w:type="default" r:id="rIdAuthorLMFtr"/>'
        if header and layout.get("title_page"):
            # No header on the title page, and the text starts at page 1
            # (as the print PDF numbers it).
            ref += '<w:pgNumType w:start="0"/><w:titlePg/>'
        doc = re.sub(r'<w:(header|footer)Reference w:type="default"[^>]*/>',
                     "", doc)
        doc, n = re.subn(r"<w:sectPr([^>]*)>",
                         lambda m: f"<w:sectPr{m.group(1)}>" + ref, doc)
        if n == 0:
            doc = doc.replace("</w:body>",
                              f"<w:sectPr>{ref}</w:sectPr></w:body>")
        if "xmlns:r=" not in doc[:doc.index(">", doc.index("<w:document"))]:
            doc = doc.replace(
                "<w:document ", '<w:document xmlns:r="http://schemas.'
                'openxmlformats.org/officeDocument/2006/relationships" ', 1)
        if watermark:
            hdr, ftr = watermark_parts(
                watermark, (fmt or {}).get("font") or "Times New Roman")
            files[FOOTER_PART] = ftr.encode("utf-8")
        else:
            hdr = f"{_XML}<w:hdr {_NS}></w:hdr>"
        if header:
            hdr = hdr.replace("</w:hdr>",
                              running_header_paragraph(*header) + "</w:hdr>")
        files[HEADER_PART] = hdr.encode("utf-8")
        rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/"
        rels = files["word/_rels/document.xml.rels"].decode("utf-8")
        rels = rels.replace(
            "</Relationships>",
            f'<Relationship Id="rIdAuthorLMHdr" Type="{rel}header" '
            'Target="headerAuthorLM.xml"/>' + (
                f'<Relationship Id="rIdAuthorLMFtr" Type="{rel}footer" '
                'Target="footerAuthorLM.xml"/>' if watermark else "")
            + "</Relationships>")
        files["word/_rels/document.xml.rels"] = rels.encode("utf-8")
        ct_base = "application/vnd.openxmlformats-officedocument.wordprocessingml."
        ct = files["[Content_Types].xml"].decode("utf-8")
        ct = ct.replace(
            "</Types>",
            f'<Override PartName="/{HEADER_PART}" ContentType="{ct_base}header+xml"/>'
            + (f'<Override PartName="/{FOOTER_PART}" ContentType="{ct_base}footer+xml"/>'
               if watermark else "") + "</Types>")
        files["[Content_Types].xml"] = ct.encode("utf-8")

    doc = re.sub(r"<w:sectPr([^>]*)>(.*?)</w:sectPr>",
                 lambda m: f"<w:sectPr{m.group(1)}>{_ordered(m.group(2))}</w:sectPr>",
                 doc, flags=re.S)
    files["word/document.xml"] = doc.encode("utf-8")
    order = ["[Content_Types].xml"] + [n for n in files
                                       if n != "[Content_Types].xml"]
    tmp = path.with_suffix(".docx.tmp")
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zout:
        for n in order:
            zout.writestr(n, files[n])
    tmp.replace(path)
