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
        "plain_headings": bool}
TITLE_PAGES = ("shunn", "plain", "")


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
    if sheet.get("title_page", "") not in TITLE_PAGES:
        raise ValueError(f"{path.name}: title_page must be one of "
                         + ", ".join(t for t in TITLE_PAGES if t))
    return sheet


def docx_format(sheet: dict) -> dict:
    """The keys `docx_style.format_styles` already takes."""
    out = {}
    for key, name in (("font", "font"), ("size", "size"),
                      ("line_spacing", "line-spacing")):
        if key in sheet:
            out[name] = sheet[key]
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
    return "\n".join(parts)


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
    if sheet.get("size"):
        out += ["-V", f"fontsize={sheet['size']:g}pt"]
    if sheet.get("line_spacing"):
        out += ["-V", f"linestretch={sheet['line_spacing']:g}"]
    if sheet.get("margin_in"):
        out += ["-V", f"geometry=margin={sheet['margin_in']:g}in"]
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
