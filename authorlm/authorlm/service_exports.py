"""Exports made to hand to an outside service: a graphics package for a
designer and a proofreading copy for a proofreader.

Both take the same selection as every other export (`--chapters`,
`--file`, `--page`, or the whole book) and write into the manuscript's
`_exports/`, so the Files page of the web app lists them for download.

- **Graphics package** (`authorlm export graphics`): one zip holding the
  cover and every picture the selection prints, each at its full stored
  size and numbered in reading order, with `contents.md` saying for each
  picture where it sits, its size in pixels and the description it was
  made from. A designer needs the originals, so the package takes the
  stored candidate, never the ebook's shrunk copy.
- **Proofreading copy** (`authorlm export proofread`): the selection as a
  Word file plus a style sheet beside it. A proofreader marks changes in
  Word; the style sheet tells them what in this book is deliberate.

The proofreading copy's format (owner): the one the Parables review copy
went out in, `PROOF_FORMAT` (Times New Roman 12, double-spaced). Every
docx option still applies: `--format` keys replace it key by key,
`--publishing-format` replaces it whole, `--watermark` names the reader.

The style sheet costs nothing: no model call. When the manuscript has the
author's own notes, `_exports/style-sheet.md` (the author writes that
file; this module never does), the style sheet is those notes alone. With
no notes it is measured from the text: words set with a capital inside a sentence (and whether the same
word also appears without one), hyphenated compounds, old forms of words,
and how the text punctuates. A proofreader reads those counts as
"this is how the book does it throughout", and queries a departure
instead of correcting the book to their own habit.
"""
from __future__ import annotations

import re
import zipfile
from collections import Counter
from pathlib import Path

from .export import (EXPORT_DIR, AddedPage, export_filename, export_published,
                     load_settings, one_off_text, publish_pages,
                     selection_slug)
from .revisions import read_manuscript_files

PROOF_FORMAT = "font=Times New Roman; size=12; line-spacing=2"
NOTES_FILE = "style-sheet.md"
STYLE_SHEET_SUFFIX = " - style sheet"
GRAPHICS_SUFFIX = " - graphics"
PROOF_SUFFIX = " - proofreading copy"

DEFAULT_ASK = (
    "Please mark typographical errors, punctuation, spelling and "
    "inconsistencies, with tracked changes. Where something looks wrong "
    "but may be meant, add a comment and leave the text as it is. The "
    "wording and the order of the text are settled.")

# Old forms a proofreader may take for mistakes. Matched as whole words.
OLD_FORMS = (
    "amongst", "aught", "betwixt", "doth", "ere", "hast", "hath", "hither",
    "lest", "naught", "nay", "nigh", "oft", "shalt", "thee", "thence",
    "thine", "thither", "thou", "thy", "unto", "whence", "whereof",
    "whereupon", "wherefore", "whilst", "whither", "wilt", "ye", "yea",
    "yonder")

# Small words that take a capital only inside a title or a name ("The
# Dharma"): listing them would bury the terms a proofreader needs.
_SMALL = frozenset("a an and at but by for in of on or the to".split())

# Verbs spelled -ise in British and -ize in American English. A bare
# "-ise" test would count rise, praise and wise.
_ISE_STEMS = (
    "actual|agon|apolog|author|bapt|categor|central|character|civil|critic|"
    "crystall|emphas|energ|final|formal|general|harmon|ideal|immortal|legal|"
    "local|material|maxim|memor|minim|modern|moral|neutral|normal|organ|"
    "personal|ration|real|recogn|special|spiritual|stabil|summar|symbol|"
    "sympath|synthes|util|visual")

_IMAGE = re.compile(r"!\[(?P<caption>[^\]]*)\]\((?P<path>[^)\s]+)\)")
_WORD = re.compile(r"[A-Za-z][A-Za-z'’]*(?:-[A-Za-z][A-Za-z'’]*)*")
_SENTENCE_END = re.compile(r"[.!?:;]['\"’”)\]]*$|^$")
_HEADING = re.compile(r"^#{1,6}\s+(.*)$")
_NOTE_MARK = re.compile(r"\[\^[^\]]+\]:?")


def _selection(manuscript: dict, only, file, added):
    """The selection's pages, as every export reads it."""
    root = Path(manuscript["path"])
    extra = None
    if file:
        file = file.strip().lstrip("./")
        if not file.endswith(".md"):
            file += ".md"
        if only:
            raise ValueError("--file and --chapters are exclusive")
        only = [file]
        if file not in read_manuscript_files(root):
            one_off = one_off_text(root, file)
            extra = {file: one_off} if one_off is not None else None
    pages, order, warnings = publish_pages(
        manuscript, "images", only, fmt="md", extra=extra, added=added)
    if not order:
        raise LookupError("the manuscript has no content files to combine")
    return pages, order, warnings, file


def _title(manuscript: dict, order: list[str], only, file, added) -> str:
    """The export's name, built as the other exports build theirs."""
    title = load_settings(manuscript)["title"] or manuscript["name"]
    if file:
        return Path(file).stem
    if only:
        return f"{title} - {selection_slug(order)}"
    if added:
        return f"{title} - with {selection_slug([p.path for p in added])}"
    return title


def _pixels(path: Path) -> str:
    try:
        from PIL import Image
        with Image.open(path) as im:
            return f"{im.width} x {im.height}"
    except Exception:  # noqa: BLE001 - a size is a courtesy, never a stop
        return "size not read"


def _plain(text: str) -> str:
    """A heading or a phrase without its markdown marks."""
    return re.sub(r"[*_`]", "", text).strip()


def _figure(cast_id: str) -> str:
    """A recurring figure's plain name, from its key: the-dead → the dead."""
    return cast_id.replace("-", " ")


def selection_pictures(manuscript: dict, pages) -> list[dict]:
    """Every picture the pages print, in reading order: {file, path,
    page, heading, caption, description, cast}. `description` is the
    full text the picture was made from, when the manuscript keeps it."""
    from .illus import ILLUS_DIR, capture_embeds, load_prompts, scan_text

    root = Path(manuscript["path"])
    prompts = load_prompts(root)
    out: list[dict] = []
    for page in pages:
        source = root / page.name
        slots: dict[str, dict] = {}
        if source.exists():
            raw = source.read_text(encoding="utf-8")
            picks = capture_embeds(raw)
            for slot in scan_text(raw, prompts):
                target = picks.get(slot.get("key") or "")
                if target:
                    slots[target] = slot
        heading = page.title
        for line in page.text.split("\n"):
            h = _HEADING.match(line)
            if h:
                heading = _plain(h.group(1))
                continue
            for m in _IMAGE.finditer(line):
                rel = m.group("path")
                if not rel.startswith(ILLUS_DIR + "/"):
                    continue
                name = rel.split("/", 1)[1]
                slot = slots.get(name, {})
                out.append({
                    "file": name, "path": root / rel, "page": page.name,
                    "heading": heading,
                    "caption": m.group("caption") or slot.get("caption") or "",
                    "description": slot.get("prompt") or "",
                    "cast": ", ".join(slot.get("cast") or [])})
    return out


def _as_docx(markdown: str) -> bytes | None:
    """The markdown as a Word file, or None without pandoc."""
    import shutil
    import subprocess
    import tempfile

    if shutil.which("pandoc") is None:
        return None
    with tempfile.TemporaryDirectory(prefix="authorlm-contents-") as tmp:
        out = Path(tmp) / "contents.docx"
        done = subprocess.run(
            ["pandoc", "--from", "markdown", "--to", "docx", "-o", str(out)],
            input=markdown, capture_output=True, text=True)
        return out.read_bytes() if done.returncode == 0 and out.exists() else None


def export_graphics(manuscript: dict, only: list[str] | None = None,
                    file: str | None = None,
                    added: list[AddedPage] | None = None) -> dict:
    """Write the graphics package of a selection: a zip in `_exports/`
    with the cover, each printed picture at full size, and contents.md.
    Returns {zip, pictures, cover, files, warnings}."""
    pages, order, warnings, file = _selection(manuscript, only, file, added)
    root = Path(manuscript["path"])
    settings = load_settings(manuscript)
    book_title = settings["title"] or manuscript["name"]
    pictures = selection_pictures(manuscript, pages)
    missing = [p for p in pictures if not p["path"].exists()]
    for p in missing:
        warnings.append(f"{p['page']}: picture {p['file']} is not in "
                        "_illustrations/ and was left out")
    pictures = [p for p in pictures if p["path"].exists()]
    cover = None
    cover_rel = (settings.get("cover_image") or "").strip()
    if cover_rel:
        if (root / cover_rel).exists():
            cover = root / cover_rel
        else:
            warnings.append(f"the cover ({cover_rel}) is not in the "
                            "manuscript folder and was left out")
    if not pictures and cover is None:
        raise LookupError("this selection prints no pictures and the "
                          "manuscript has no cover: nothing to package")

    title = _title(manuscript, order, only, file, added) + GRAPHICS_SUFFIX
    export_dir = root / EXPORT_DIR
    export_dir.mkdir(exist_ok=True)
    stem = export_filename(title)[:-3]  # export_filename ends in .md
    zip_path = export_dir / f"{stem}.zip"
    folder = stem

    lines = [f"# {book_title}: graphics package", ""]
    author = (manuscript.get("author") or "").strip()
    if author:
        lines += [f"By {author}.", ""]
    lines += [f"{len(pictures)} picture(s)"
              + (" and the cover" if cover else "")
              + ", each at the full size it is stored in. They are numbered "
              "in the order a reader meets them.", ""]
    from .illus import cast_index

    cast, _problems = cast_index(root)
    figures: dict[str, list[int]] = {}
    width = max(2, len(str(len(pictures))))
    entries: list[tuple[Path, str]] = []
    if cover:
        arc = f"{'0' * width}-cover{cover.suffix.lower()}"
        entries.append((cover, arc))
        lines += ["## Cover", "", f"- File: `{arc}`",
                  f"- Size in pixels: {_pixels(cover)}", ""]
    # A designer knows the book by its headings, not by the manuscript's
    # file names or a candidate's code: a picture is named for the heading
    # it sits under, and a figure for its plain name.
    seen: dict[str, str] = {}
    used: Counter[str] = Counter()
    for n, p in enumerate(pictures, start=1):
        if p["file"] in seen:
            arc = seen[p["file"]]
        else:
            slug = re.sub(r"[^a-z0-9]+", "-", p["heading"].lower()).strip("-") \
                or "picture"
            used[slug] += 1
            if used[slug] > 1:
                slug += f"-{used[slug]}"
            arc = f"{n:0{width}d}-{slug}{p['path'].suffix.lower()}"
            seen[p["file"]] = arc
            entries.append((p["path"], arc))
        names = [c.strip() for c in p["cast"].split(",") if c.strip()]
        for cid in names:
            figures.setdefault(cid, []).append(n)
        lines += [f"## {n}. {p['heading']}", "", f"- File: `{arc}`",
                  f"- Size in pixels: {_pixels(p['path'])}"]
        if p["caption"]:
            lines.append(f"- Caption printed under it: {p['caption']}")
        if names:
            lines.append("- Recurring figures in it: "
                         + ", ".join(_figure(c) for c in names))
        lines.append("")
        if p["description"]:
            lines += ["What it was meant to show:", "",
                      f"> {p['description']}", ""]
    if figures:
        lines += ["## Recurring figures", "",
                  "A figure that appears in more than one picture should "
                  "look the same in each.", ""]
        for cid, where in figures.items():
            line = (f"- **{_figure(cid)}**: picture"
                    f"{'s' if len(where) > 1 else ''} "
                    + ", ".join(str(n) for n in where))
            about = (cast.get(cid) or {}).get("prompt") or ""
            lines.append(line + (f". {about}" if about else ""))
        lines.append("")
    contents = "\n".join(lines).rstrip() + "\n"
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr(f"{folder}/contents.md", contents)
        # The same page as a Word file: a designer's computer, and Google
        # Drive's preview, open that; neither shows a .md file.
        word = _as_docx(contents)
        if word:
            z.writestr(f"{folder}/contents.docx", word)
        for path, arc in entries:
            # Pictures are compressed already; storing them keeps it quick.
            z.write(path, f"{folder}/{arc}", zipfile.ZIP_STORED)
    return {"zip": str(zip_path), "pictures": len(pictures),
            "cover": bool(cover), "files": order, "warnings": warnings}


def _prose(pages) -> list[str]:
    """The pages' paragraphs as plain running text: no headings, tags,
    pictures, note marks or emphasis marks."""
    out: list[str] = []
    for page in pages:
        for block in re.split(r"\n\s*\n", page.text):
            block = block.strip()
            if not block or block.startswith(("#", "![", "[", ":::", "---")):
                continue
            block = _NOTE_MARK.sub("", block)
            block = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", block)
            block = re.sub(r"[*_`>]", "", block)
            out.append(" ".join(block.split()))
    return out


def measure(pages) -> dict:
    """What the text itself shows a proofreader. Pure counting.

    `capitals`: words set with a capital where a sentence does not start,
    with how often, and how often the same word appears without one.
    `hyphens`: hyphenated compounds. `old_forms`: words from OLD_FORMS.
    `punctuation`: counts that show the text's habits."""
    paragraphs = _prose(pages)
    capital: Counter[str] = Counter()
    lower: Counter[str] = Counter()
    hyphens: Counter[str] = Counter()
    old: Counter[str] = Counter()
    words = 0
    for para in paragraphs:
        for m in _WORD.finditer(para):
            word = m.group(0)
            words += 1
            lead = para[:m.start()].rstrip()
            starts = bool(_SENTENCE_END.search(lead[-4:] if lead else ""))
            opener = lead.endswith(("“", '"', "‘", "(", "—", "–"))
            if word.endswith(("'s", "’s")):
                word = word[:-2]  # Jung's counts as Jung
            if not word:
                continue
            if "-" in word:
                hyphens[word.lower()] += 1
            bare = word.lower().strip("'’")
            if bare in OLD_FORMS:
                old[bare] += 1
            if word[0].isupper() and word != "I" and not word.startswith(("I'", "I’")):
                if not starts and not opener and word.lower() not in _SMALL:
                    capital[word] += 1
            elif word[0].islower():
                lower[word] += 1
    text = "\n".join(paragraphs)
    series = len(re.findall(r"\w+, \w+(?: \w+)?,? (?:and|or) ", text))
    serial = len(re.findall(r"\w+, \w+(?: \w+)?, (?:and|or) ", text))
    punctuation = {
        "serial_comma": serial, "no_serial_comma": series - serial,
        "em_dash": text.count("—"), "en_dash": text.count("–"),
        "spaced_em_dash": len(re.findall(r" — ", text)),
        "curly_double": text.count("“"), "straight_double": text.count('"'),
        "curly_single_open": text.count("‘"),
        "ellipsis_char": text.count("…"), "three_dots": text.count("..."),
        "ise": len(re.findall(rf"\b(?:{_ISE_STEMS})is(?:e|es|ed|ing|ation)\b",
                              text, re.I)),
        "ize": len(re.findall(rf"\b(?:{_ISE_STEMS})iz(?:e|es|ed|ing|ation)\b",
                              text, re.I)),
        "our": len(re.findall(r"\b(?:col|hon|fav|lab|neighb|behavi|"
                              r"harb|rum|vig|sav)our", text, re.I)),
        "or": len(re.findall(r"\b(?:col|hon|fav|lab|neighb|behavi|"
                             r"harb|rum|vig|sav)or(?!ou)", text, re.I)),
    }
    return {"words": words,
            "capitals": [(w, n, lower.get(w.lower(), 0))
                         for w, n in sorted(capital.items(),
                                            key=lambda kv: (-kv[1], kv[0]))],
            "hyphens": sorted(hyphens.items(), key=lambda kv: (-kv[1], kv[0])),
            "old_forms": sorted(old.items(), key=lambda kv: (-kv[1], kv[0])),
            "punctuation": punctuation}


def _habit(first: int, second: int, a: str, b: str) -> str:
    if not first and not second:
        return "does not come up"
    if first and second:
        return f"{a} {first} time(s), {b} {second} time(s): please query"
    return f"{a}, throughout ({first})" if first else f"{b}, throughout ({second})"


def style_sheet(manuscript: dict, pages, notes: str = "") -> str:
    """The style sheet's markdown: the author's notes, then what the
    text shows."""
    settings = load_settings(manuscript)
    title = settings["title"] or manuscript["name"]
    author = (manuscript.get("author") or "").strip()
    lines = [f"# Style sheet: {title}", ""]
    if author:
        lines += [f"By {author}.", ""]
    if notes.strip():
        # The author has said what the proofreader needs to know: the sheet
        # is those notes and nothing more (owner: the measured lists made it
        # "overly detailed"). The counts below are for a book with no notes.
        return "\n".join(lines + [notes.strip()]).rstrip() + "\n"
    found = measure(pages)
    p = found["punctuation"]
    lines += [f"For the proofreading copy of {len(pages)} section(s), about "
              f"{round(found['words'], -2):,} words:", ""]
    lines += [f"- {_plain(page.title)}" for page in pages]
    lines += ["", "## What is asked", ""]
    lines += [DEFAULT_ASK, ""]
    lines += ["## How this text does things", "",
              "Measured from the text. Where it does one thing throughout, "
              "that is the book's style; please query a departure from it "
              "and do not change the book to another style.", "",
              # A count cannot tell a list without the comma from a pair
              # after a comma ("the Dead, unconvinced and shaken"), so the
              # second number is offered as places to look, not as a verdict.
              f"- Comma before the last item of a list: used "
              f"{p['serial_comma']} time(s)"
              + (f". {p['no_serial_comma']} other place(s) have a comma and "
                 "then 'and' or 'or' with none before it; most will be pairs, "
                 "not lists" if p["no_serial_comma"] else ""),
              f"- Dashes: {p['em_dash']} em dash(es), of which "
              f"{p['spaced_em_dash']} with a space each side; "
              f"{p['en_dash']} en dash(es)",
              f"- Double quotation marks: "
              f"{_habit(p['curly_double'], p['straight_double'], 'curly', 'straight')}",
              f"- Ellipsis: "
              f"{_habit(p['ellipsis_char'], p['three_dots'], 'the single character', 'three full stops')}",
              f"- Words in -ise or -ize: "
              f"{_habit(p['ize'], p['ise'], '-ize', '-ise')}",
              f"- Words such as colour or color: "
              f"{_habit(p['or'], p['our'], '-or', '-our')}", ""]
    lines += ["## Words set with a capital inside a sentence", "",
              "Names, and terms this book capitalises on purpose. Where a "
              "word appears both ways, both are listed: the difference may "
              "be meant, so please query it.", ""]
    if found["capitals"]:
        lines += ["| Word | With a capital | Without |", "|---|---|---|"]
        lines += [f"| {w} | {n} | {low or ''} |"
                  for w, n, low in found["capitals"]]
    else:
        lines.append("None.")
    lines += ["", "## Old forms of words, used on purpose", ""]
    lines.append(", ".join(f"{w} ({n})" for w, n in found["old_forms"])
                 if found["old_forms"] else "None.")
    lines += ["", "## Hyphenated compounds", ""]
    lines.append(", ".join(f"{w} ({n})" if n > 1 else w
                           for w, n in found["hyphens"])
                 if found["hyphens"] else "None.")
    return "\n".join(lines).rstrip() + "\n"


_BYLINE = re.compile(
    r'<w:p>(?:(?!</w:p>).)*?<w:pStyle w:val="Author"\s*/>.*?</w:p>', re.DOTALL)


def _drop_byline(docx: Path) -> None:
    """Take out the author line pandoc sets above the first page from the
    file's metadata. It is not the book's text: the book's own title page
    follows it, and a proofreader would mark it as a stray line."""
    kept = docx.with_name(docx.name + ".tmp")
    with zipfile.ZipFile(docx) as src, \
            zipfile.ZipFile(kept, "w", zipfile.ZIP_DEFLATED) as out:
        for item in src.infolist():
            data = src.read(item.filename)
            if item.filename == "word/document.xml":
                data = _BYLINE.sub("", data.decode("utf-8"), count=1).encode("utf-8")
            out.writestr(item, data)
    kept.replace(docx)


def export_proofread(db, manuscript: dict, only: list[str] | None = None,
                     file: str | None = None,
                     added: list[AddedPage] | None = None,
                     variant: str | None = None,
                     watermark: str | None = None,
                     docx_format: str | None = None,
                     publishing_format: str | None = None) -> dict:
    """Write a proofreading copy of a selection: the Word file and its
    style sheet, both in `_exports/`. Returns {docx, style_sheet,
    style_sheet_markdown, notes, files, warnings}."""
    import shutil
    import subprocess

    from . import docx_style

    spec = docx_format
    if not publishing_format:
        # --format keys replace the proofreading format's, key by key.
        merged = {**docx_style.parse_format(PROOF_FORMAT),
                  **(docx_style.parse_format(docx_format) if docx_format else {})}
        spec = "; ".join(f"{k}={v}" for k, v in merged.items())
    # The build writes under the plain docx export's name (worked out here
    # as export_published works it out). A plain export already there is
    # set aside and put back, so this never replaces it.
    _pages, order, _w, named = _selection(manuscript, only, file, added)
    plain = _title(manuscript, order, only, named, added)
    if publishing_format:
        plain += f" - {publishing_format.strip().lower()}"
    if (watermark or "").strip():
        plain += f" - {watermark.strip()}"
    export_dir = Path(manuscript["path"]) / EXPORT_DIR
    aside = []
    for suffix in (".md", ".docx"):
        path = export_dir / (export_filename(plain)[:-3] + suffix)
        if path.exists():
            kept = path.with_name(path.name + ".kept")
            path.replace(kept)
            aside.append((kept, path))
    try:
        result = export_published(
            db, manuscript, fmt="docx", variant=variant, only=only, file=file,
            watermark=watermark, docx_format=spec,
            publishing_format=publishing_format, added=added)
        built = Path(result["docx"])
        docx = built.with_name(built.stem + PROOF_SUFFIX + ".docx.new")
        built.replace(docx)
        _drop_byline(docx)
        Path(result["markdown"]).unlink(missing_ok=True)
    finally:
        for kept, path in aside:
            kept.replace(path)
    final = docx.with_name(docx.name[:-len(".new")])
    docx.replace(final)
    docx = final

    pages, _order, _warnings, _file = _selection(manuscript, only, file, added)
    root = Path(manuscript["path"])
    notes_path = root / EXPORT_DIR / NOTES_FILE
    notes = notes_path.read_text(encoding="utf-8") if notes_path.exists() else ""
    sheet_md = docx.with_name(built.stem + STYLE_SHEET_SUFFIX + ".md")
    sheet_md.write_text(style_sheet(manuscript, pages, notes), encoding="utf-8")
    if shutil.which("pandoc") is None:
        raise RuntimeError("pandoc is required for the style sheet — "
                           "brew install pandoc")
    sheet_docx = sheet_md.with_suffix(".docx")
    done = subprocess.run(
        ["pandoc", str(sheet_md), "-o", str(sheet_docx), "--from",
         "markdown", "--to", "docx"], capture_output=True, text=True)
    if done.returncode != 0:
        raise RuntimeError(f"pandoc failed on the style sheet: {done.stderr.strip()}")
    return {"docx": str(docx), "style_sheet": str(sheet_docx),
            "style_sheet_markdown": str(sheet_md),
            "notes": str(notes_path) if notes else "",
            "notes_path": str(notes_path),
            "files": result["files"], "warnings": result["warnings"]}
