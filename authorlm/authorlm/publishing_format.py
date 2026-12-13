"""Named publishing formats: a stylesheet chosen by name for an export.

`authorlm export docx|pdf|epub --publishing-format NAME` lays the book out
by the stylesheet `publication/formats/NAME.toml` (owner, 2026-12-01:
"not a lint or a filter to fix words; just a name that maps to a
stylesheet that can be used in PDF, epub, docx or other exports"). A
format changes how the text is set, never what it says. Adding a format
is adding one TOML file; `names()` lists them.

A stylesheet's keys (every key optional; absent = the export's default):

- font, size (pt), line_spacing (1 single, 2 double), footnote_spacing
- margin_in, indent_in (first-line indent; paragraphs then have no gap),
  align ("left" = ragged right)
- chapter_drop_in: each essay starts a new page, its title this far down
- scene_break: the text that replaces a thematic break (`---`) in the body
- running_header: page-header template; {surname}, {short_title}, {page}
- title_page: "shunn" (contact block top left, word count top right,
  title and byline mid-page) or "plain" (title and byline centered)
- word_count_round: the title page's word count is rounded to this
- plain_headings: headings in the text's own colour (black), not the
  writer's accent colour
- bold_headings: headings bold in Word and in a Doc tab (a print PDF's
  always are)
- page: "letter" or "a4"
- margin_top_in, margin_bottom_in, margin_left_in, margin_right_in: one
  side each; a side not named takes margin_in
- h1, h2, h3 (pt): heading sizes
- space_after_pt: space after every paragraph, list item and heading
- heading_space_before_pt: space before a heading
- list_indent_in: how far a list item's text sits from the margin
- continuous: true = a file does not start a new page and its first
  heading is set like any other (a one-page document, not a book)
- page_numbers: false = no page number
- hyphenate: false = a PDF breaks no word at a line end and sets one
  space after a full stop, as Word and a Doc tab do
- clean_copy: true = a PDF is always the clean copy (no review notice,
  footer or watermark), without --print-ready

A manuscript makes one format its own with the export setting
`publishing_format` (`authorlm export set publishing_format NAME`, in
`_exports/settings.toml`): its docx and pdf exports then use it without
the flag and keep their plain file names, and `doc push` sets each Doc tab
in it (`doc_tab_style`: page, margins, font, sizes, spacing, list indent).

Each output takes what it can express. Docx and PDF take all of it; a
PDF takes it only as a clean print copy (`--print-ready`), since the
review copy's notice page and footer own the page style. Epub is
reflowable, so it takes the type and paragraph rules and the scene
break; margins, the running header and the title page are left out and
named in a warning.

The title page's contact block and the header's surname and short title
come from the manuscript's export settings (`contact`, `surname`,
`short_title` in `_exports/settings.toml`), not from the stylesheet: they
are the author's, and private.
"""
from __future__ import annotations

import re
import tomllib
from pathlib import Path

FORMATS_DIR = Path(__file__).with_name("publication") / "formats"

KEYS = {"title": str, "font": str, "size": float, "line_spacing": float,
        "footnote_spacing": float, "margin_in": float, "indent_in": float,
        "align": str, "chapter_drop_in": float, "scene_break": str,
        "running_header": str, "title_page": str, "word_count_round": int,
        "plain_headings": bool, "bold_headings": bool, "page": str, "margin_top_in": float,
        "margin_bottom_in": float, "margin_left_in": float,
        "margin_right_in": float, "h1": float, "h2": float, "h3": float,
        "space_after_pt": float, "heading_space_before_pt": float,
        "list_indent_in": float, "continuous": bool, "page_numbers": bool,
        "clean_copy": bool, "hyphenate": bool}
TITLE_PAGES = ("shunn", "plain", "")
PAGES = {"letter": (8.5, 11.0), "a4": (8.27, 11.69)}   # inches
SIDES = ("top", "bottom", "left", "right")
# Where Microsoft Office keeps its faces on a Mac: they are not installed
# for other programs, so a PDF loads them from here by file name.
OFFICE_FONTS = Path("/Applications/Microsoft Word.app/Contents/Resources/DFonts")


def names() -> list[str]:
    return sorted(p.stem for p in FORMATS_DIR.glob("*.toml"))


def load(name: str) -> dict:
    """The stylesheet called `name`, checked: unknown keys, wrong types
    and unknown title pages raise ValueError naming the problem."""
    path = FORMATS_DIR / f"{name}.toml"
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", name or "") or not path.is_file():
        raise ValueError(f"unknown publishing format '{name}' — one of "
                         + ", ".join(names()))
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    sheet: dict = {"name": name}
    for key, value in raw.items():
        kind = KEYS.get(key)
        if kind is None:
            raise ValueError(f"{path.name}: unknown key '{key}'")
        if kind is bool:
            if not isinstance(value, bool):
                raise ValueError(f"{path.name}: '{key}' must be true or false")
        elif kind is str and not isinstance(value, str) or (
                kind is not str and not isinstance(value, (int, float))):
            raise ValueError(f"{path.name}: '{key}' must be "
                             + ("text" if kind is str else "a number"))
        sheet[key] = kind(value)
    if sheet.get("page", "letter") not in PAGES:
        raise ValueError(f"{path.name}: page must be one of "
                         + ", ".join(PAGES))
    if sheet.get("title_page", "") not in TITLE_PAGES:
        raise ValueError(f"{path.name}: title_page must be one of "
                         + ", ".join(t for t in TITLE_PAGES if t))
    return sheet


def margins(sheet: dict) -> dict | None:
    """Each side's margin in inches, or None when the sheet names none."""
    if not any(k in sheet for k in ("margin_in",
                                    *(f"margin_{s}_in" for s in SIDES))):
        return None
    return {s: float(sheet.get(f"margin_{s}_in", sheet.get("margin_in", 1)))
            for s in SIDES}


def docx_format(sheet: dict) -> dict:
    """The keys `docx_style.format_styles` already takes."""
    out = {}
    for key, name in (("font", "font"), ("size", "size"),
                      ("line_spacing", "line-spacing"), ("h1", "h1"),
                      ("h2", "h2"), ("h3", "h3"),
                      ("space_after_pt", "space-after"),
                      ("heading_space_before_pt", "heading-space-before"),
                      ("list_indent_in", "list-indent"),
                      ("continuous", "continuous"),
                      ("bold_headings", "bold-headings")):
        if key in sheet:
            out[name] = sheet[key]
    return out


def docx_page(sheet: dict) -> dict:
    """Page size and margins for `docx_style.apply`'s layout, in twips."""
    out: dict = {}
    sides = margins(sheet)
    if sides:
        out["margins"] = {s: round(1440 * v) for s, v in sides.items()}
    if "page" in sheet:
        w, h = PAGES[sheet["page"]]
        out["page"] = (round(1440 * w), round(1440 * h))
    if sheet.get("page_numbers") is False:
        out["no_page_numbers"] = True
    return out


def doc_tab_style(sheet: dict) -> dict:
    """What `gdocs.apply_tab_format` sets on a Google Doc tab, in points:
    the page, the named styles' face, sizes and spacing, the list indent."""
    out: dict = {"font": sheet.get("font"), "size": sheet.get("size"),
                 "line_spacing": round(100 * sheet["line_spacing"])
                 if sheet.get("line_spacing") else None,
                 "bold_headings": bool(sheet.get("bold_headings")),
                 "plain_headings": bool(sheet.get("plain_headings")),
                 "space_after": sheet.get("space_after_pt"),
                 "heading_space_before": sheet.get("heading_space_before_pt"),
                 "headings": {n: sheet[f"h{n}"] for n in (1, 2, 3)
                              if f"h{n}" in sheet},
                 "list_indent": 72 * sheet["list_indent_in"]
                 if "list_indent_in" in sheet else None}
    sides = margins(sheet)
    if sides:
        out["margins"] = {s: 72 * v for s, v in sides.items()}
    if "page" in sheet:
        w, h = PAGES[sheet["page"]]
        out["page"] = (72 * w, 72 * h)
    return out


def word_count(text: str) -> int:
    """Words a reader reads in the published markdown: div fences, raw
    blocks, link targets, images and markup left out; footnotes counted."""
    text = re.sub(r"```\{=\w+\}.*?```", " ", text, flags=re.S)
    text = re.sub(r"^:::.*$", " ", text, flags=re.M)
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", text)
    text = re.sub(r"\]\([^)]*\)", "]", text)
    text = re.sub(r"\[\^[^\]]+\]:?", " ", text)
    text = re.sub(r"\{[^}]*\}", " ", text)
    return len(re.findall(r"[A-Za-z0-9][A-Za-z0-9'’\-]*", text))


def rounded(count: int, step: int) -> int:
    step = max(int(step or 1), 1)
    return max(step, int(round(count / step)) * step) if count else 0


def header_text(sheet: dict, surname: str, short_title: str) -> tuple[str, str]:
    """The running header split at {page}: (text before, text after)."""
    template = sheet.get("running_header", "")
    filled = template.replace("{surname}", surname).replace(
        "{short_title}", short_title)
    before, _, after = filled.partition("{page}")
    return before, after


_BREAK = re.compile(r"^ {0,3}([-*_])( *\1){2,} *$")


def scene_breaks(text: str, mark: str, fmt: str) -> tuple[str, int]:
    """Replace each thematic break that sits between paragraphs of the
    body with `mark`, centered, in the writer's own terms. A break with
    no prose after it before the file's end or its footnotes (the rule a
    file draws above its notes) is left as it is. Returns the text and
    how many breaks were replaced."""
    lines = text.split("\n")
    out: list[str] = []
    replaced = 0
    for i, line in enumerate(lines):
        prev_blank = i == 0 or not lines[i - 1].strip()
        if not (_BREAK.match(line) and prev_blank):
            out.append(line)
            continue
        following = next((l for l in lines[i + 1:] if l.strip()), "")
        if not following or following.startswith(("[^", ":::")):
            out.append(line)
            continue
        replaced += 1
        if fmt == "pdf":
            tex = mark.replace("\\", "\\textbackslash{}").replace(
                "#", "\\#").replace("&", "\\&").replace("%", "\\%")
            out.append(f"```{{=latex}}\n\\begin{{center}}{tex}\\end{{center}}\n```")
        else:
            md = re.sub(r"([\\`*_#\[\]])", r"\\\1", mark)
            out.append(f'::: {{.scene-break custom-style="Scene Break"}}\n{md}\n:::')
    return "\n".join(out), replaced


def _tex(text: str) -> str:
    for a, b in (("\\", "\\textbackslash{}"), ("&", "\\&"), ("%", "\\%"),
                 ("$", "\\$"), ("#", "\\#"), ("_", "\\_"), ("{", "\\{"),
                 ("}", "\\}"), ("~", "\\textasciitilde{}"),
                 ("^", "\\textasciicircum{}")):
        text = text.replace(a, b)
    return text.replace("\\textbackslash\\{\\}", "\\textbackslash{}")


def latex_header(sheet: dict, surname: str, short_title: str) -> str:
    """Preamble lines for a print PDF: the running header, and each
    essay's drop."""
    parts = []
    before, after = header_text(sheet, surname, short_title)
    if before or after:
        parts += ["\\usepackage{fancyhdr}", "\\pagestyle{fancy}",
                  "\\fancyhf{}", "\\renewcommand{\\headrulewidth}{0pt}",
                  f"\\fancyhead[R]{{{_tex(before)}\\thepage{{}}{_tex(after)}}}",
                  "\\fancypagestyle{plain}{\\fancyhf{}"
                  "\\renewcommand{\\headrulewidth}{0pt}"
                  f"\\fancyhead[R]{{{_tex(before)}\\thepage{{}}{_tex(after)}}}}}"]
    drop = sheet.get("chapter_drop_in", 0)
    parts.append("\\renewcommand{\\AuthorLMEssayBreak}{\\newpage"
                 + (f"\\vspace*{{{drop:g}in}}" if drop else "") + "}")
    if sheet.get("align") == "left":
        parts += ["\\usepackage{ragged2e}", "\\AtBeginDocument{\\RaggedRight}"]
    if sheet.get("indent_in"):
        parts += ["\\usepackage{indentfirst}",  # the first paragraph too
                  f"\\setlength{{\\parindent}}{{{sheet['indent_in']:g}in}}"]
    parts += _latex_type(sheet)
    return "\n".join(parts)


def office_font(font: str | None) -> bool:
    """True when `font` is one of Office's own faces on this machine."""
    return bool(font) and (OFFICE_FONTS / f"{font}.ttf").is_file()


def _latex_type(sheet: dict) -> list[str]:
    """Sizes, spacing, list indent and the face's files for a print PDF."""
    parts: list[str] = []
    size = sheet.get("size")
    # Single leading here: pandoc's linestretch (pdf_variables) multiplies
    # it by line_spacing, so the sheet's spacing is applied once.
    lead = 1.2
    after = sheet.get("space_after_pt")
    before = sheet.get("heading_space_before_pt")
    font = sheet.get("font")
    if office_font(font):
        # Not installed for other programs: load the four files by name.
        low = font.lower()
        have = {p.name.lower(): p.name for p in OFFICE_FONTS.iterdir()}
        faces = [f"{k}={have[low + sfx + '.ttf']}" for k, sfx in
                 (("BoldFont", "b"), ("ItalicFont", "i"),
                  ("BoldItalicFont", "z")) if low + sfx + ".ttf" in have]
        parts.append(f"\\setmainfont{{{have[low + '.ttf']}}}[Path={OFFICE_FONTS}/"
                     + "".join(f",{f}" for f in faces) + "]")
    if size and size not in (10, 11, 12):
        # The class knows only 10, 11 and 12 points: set the size itself.
        parts.append("\\AtBeginDocument{\\fontsize{%g}{%g}\\selectfont}"
                     % (size, size * lead))
        parts.append("\\renewcommand{\\normalsize}{\\fontsize{%g}{%g}"
                     "\\selectfont}" % (size, size * lead))
    heads = {n: sheet[f"h{n}"] for n in (1, 2, 3) if f"h{n}" in sheet}
    if heads or before is not None or sheet.get("continuous"):
        parts.append("\\usepackage{titlesec}")
        for n, cmd in ((1, "section"), (2, "subsection"),
                       (3, "subsubsection")):
            pt = heads.get(n)
            face = ("\\fontsize{%g}{%g}\\selectfont" % (pt, pt * lead)
                    if pt else "")
            parts.append(f"\\titleformat{{\\{cmd}}}{{\\normalfont{face}"
                         "\\bfseries}{}{0pt}{}")
            parts.append(f"\\titlespacing*{{\\{cmd}}}{{0pt}}"
                         f"{{{before or 0:g}pt}}{{{after or 0:g}pt}}")
    if after is not None:
        parts += [f"\\setlength{{\\parskip}}{{{after:g}pt}}",
                  "\\setlength{\\parindent}{0pt}"]
    if "list_indent_in" in sheet or after is not None:
        gap = f"{after or 0:g}pt"
        left = (f"leftmargin={sheet['list_indent_in']:g}in,"
                if "list_indent_in" in sheet else "")
        parts += ["\\usepackage{enumitem}",
                  f"\\setlist{{{left}itemsep={gap},parsep=0pt,topsep=0pt,"
                  "partopsep=0pt}",
                  "\\AtBeginDocument{\\renewcommand{\\tightlist}{"
                  f"\\setlength{{\\itemsep}}{{{gap}}}"
                  "\\setlength{\\parskip}{0pt}}}"]
    if sheet.get("continuous"):
        parts.append("\\renewcommand{\\AuthorLMEssayBreak}{}")
    if sheet.get("hyphenate") is False:
        # As Word and a Doc tab set it: no word broken at a line end, one
        # space after a full stop.
        parts += ["\\hyphenpenalty=10000", "\\exhyphenpenalty=10000",
                  "\\frenchspacing"]
    if sheet.get("page_numbers") is False:
        parts.append("\\pagestyle{empty}")
    return parts


def latex_title_page(sheet: dict, title: str, author: str,
                     contact: list[str], words: int) -> str:
    kind = sheet.get("title_page", "")
    drop = sheet.get("chapter_drop_in", 0)
    # The first essay's drop: \AuthorLMEssayBreak (latex_header) drops
    # only the essays after it.
    lead = (f"```{{=latex}}\n\\vspace*{{{drop:g}in}}\n```\n\n" if drop else "")
    if not kind:
        return lead
    head = ""
    if kind == "shunn":
        block = "\\\\".join(_tex(c) for c in contact) or _tex(author)
        count = f"about {words:,} words" if words else ""
        head = ("\\noindent\\begin{minipage}[t]{0.6\\textwidth}\\raggedright "
                f"{block}\\end{{minipage}}\\hfill"
                f"\\begin{{minipage}}[t]{{0.35\\textwidth}}\\raggedleft {_tex(count)}"
                "\\end{minipage}")
    by = f"\\\\[2ex] by {_tex(author)}" if author else ""
    return ("```{=latex}\n\\begin{titlepage}\n" + head
            + "\n\\vspace*{\\fill}\n\\begin{center}"
            f"{{\\large {_tex(title.upper() if kind == 'shunn' else title)}}}"
            f"{by}\\end{{center}}\n\\vspace*{{\\fill}}\n\\end{{titlepage}}\n```\n\n"
            + lead)


def pdf_variables(sheet: dict) -> list[str]:
    out = []
    if sheet.get("size") in (10, 11, 12):
        out += ["-V", f"fontsize={sheet['size']:g}pt"]
    if sheet.get("line_spacing"):
        out += ["-V", f"linestretch={sheet['line_spacing']:g}"]
    sides = margins(sheet)
    if sides:
        out += ["-V", "geometry=" + ",".join(
            f"{s}={v:g}in" for s, v in sides.items())]
    if "page" in sheet:
        out += ["-V", f"papersize={sheet['page']}"]
    if sheet.get("indent_in"):
        out += ["-V", "indent=true"]
    return out


def epub_css(sheet: dict) -> str:
    rules = []
    body = []
    if sheet.get("font"):
        body.append(f'font-family: "{sheet["font"]}", serif;')
    if sheet.get("line_spacing"):
        body.append(f"line-height: {1.2 * sheet['line_spacing']:g};")
    if body:
        rules.append("body { " + " ".join(body) + " }")
    if sheet.get("indent_in"):
        rules.append(f"p {{ text-indent: {sheet['indent_in'] * 3:g}em; "
                     "margin-top: 0; margin-bottom: 0; }")
    if sheet.get("align") == "left":
        rules.append("p { text-align: left; }")
    rules.append(".scene-break p { text-align: center; text-indent: 0; "
                 "margin: 1em 0; }")
    return "\n".join(rules) + "\n"


EPUB_LEFT_OUT = ("margin_in", "running_header", "title_page", "chapter_drop_in")


def doctor_check() -> dict:
    """`authorlm doctor`: every stylesheet in publication/formats loads."""
    bad = []
    for name in names():
        try:
            load(name)
        except ValueError as err:
            bad.append(str(err))
    return {"name": "publishing formats", "ok": not bad and bool(names()),
            "state": ", ".join(names()) or "none",
            "detail": "; ".join(bad) or "every stylesheet loads",
            "fix": f"correct the stylesheet in {FORMATS_DIR}" if bad else ""}
