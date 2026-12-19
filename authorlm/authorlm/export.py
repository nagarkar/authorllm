"""Single-file manuscript export — a transient, regenerate-on-demand artifact.

`doc create-manuscript` combines every content file (reading order per
toc.toml) into `_exports/<Manuscript Name>.md` and mirrors it to one Google
Doc named after the manuscript (`drive_upload` holds the Drive half). Both
artifacts are disposable: neither is ever observed (the underscore directory
is invisible to collection; the Doc is push-only, never reconciled or
pulled), and every export overwrites them in place — the same local file,
the same Doc id. Delete either freely; the next export recreates it.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from . import directive_tags
from .db import Database
from .normalize import normalize_markdown
from .media_tags import scan_text as media_scan, strip_for_book
from .revisions import is_placeholder, read_manuscript_files
from .structure import (is_continuation, place_page, reading_order,
                        select_chapters, selection_parents, title_of)

EXPORT_DIR = "_exports"
PUBLICATION_DIR = Path(__file__).with_name("publication")
_UNSAFE = re.compile(r'[\\/:*?"<>|#]')


def export_filename(name: str) -> str:
    cleaned = _UNSAFE.sub("-", name.strip()).strip()
    if not cleaned:
        raise ValueError("empty manuscript name")
    return cleaned + ".md"


_NOTE_LABEL = re.compile(r"\[\^([A-Za-z0-9_-]+)\]")


def footnote_prefixes(names: list[str]) -> dict[str, str]:
    """Per-file namespace tokens for footnote labels in combined exports:
    the shortest unique prefix of each file's stem — the first letter,
    extended to k+1 letters wherever two files collide on their first k
    (the author's scheme, it-9e6b7613a5c5). An exhausted stem uses its
    whole self. Nested paths may share a stem (`intro.md` and
    `part2/intro.md`); when prefixing still leaves duplicate tokens,
    later names get a numeric suffix so pandoc cannot bind two files'
    footnotes to one definition."""
    stems = {name: Path(name).stem for name in names}
    tokens: dict[str, str] = {}
    for name, stem in stems.items():
        others = [s for n, s in stems.items() if n != name]
        k = 1
        while k < len(stem) and any(o[:k] == stem[:k] for o in others):
            k += 1
        tokens[name] = stem[:k]
    # Stem prefixes alone are not injective when two paths share a stem:
    # both exhaust to the full stem and would emit the same [^token-…]
    # labels. Disambiguate in caller order so the map stays unique.
    used: set[str] = set()
    for name in names:
        tok = tokens[name]
        if tok not in used:
            used.add(tok)
            continue
        n = 2
        while f"{tok}-{n}" in used:
            n += 1
        tokens[name] = f"{tok}-{n}"
        used.add(tokens[name])
    return tokens


def namespace_footnotes(text: str, token: str) -> str:
    """[^X] → [^token-X] on every reference and definition, so labels
    stay unique after concatenation. Labels never render — the reader's
    footnote numbering is untouched; only the collision goes away."""
    return _NOTE_LABEL.sub(lambda m: f"[^{token}-{m.group(1)}]", text)


# ------------------------------------------------ per-output regions

# Output names an [Omit:] / [Only:] tag may address. `doc` is the
# push-only export Doc; `audio` is the stripped (audio-clean) markdown.
OUTPUTS = ("pdf", "docx", "epub", "md", "doc", "audio")
# `[Omit: all]` names every output above, present and future, the export
# Doc included. The Doc TABS are not an output: a tab is the working
# surface and carries the region, tags and all, on every push and pull.
ALL_OUTPUTS = "all"
_REGION_OPEN = re.compile(
    r"^\[(?P<kind>Omit|Only):\s*(?P<names>[^\]]*)\]\s*$", re.IGNORECASE)
_REGION_CLOSE = re.compile(r"^\[/(?P<kind>Omit|Only)\]\s*$", re.IGNORECASE)


def published_text(text: str, keep_places: bool = False) -> str:
    """The text without its `[Omit: all]` regions (markers included): what
    reaches some output of the book. Such a region is the author's working
    note, never the manuscript, so the dev edit's file references and the
    lint pass over it. With `keep_places` each omitted character but the
    line breaks becomes a space instead: same length, same lines, so a
    finding's line and an edit's offsets hold in the text as written (the
    way `proof.masked` blanks code). Regions nested inside are skipped with
    it; a region left open runs to the end."""
    out: list[str] = []
    depth = 0
    for line in text.split("\n"):
        bare = line.strip()
        if depth:
            if _REGION_OPEN.match(bare):
                depth += 1
            elif _REGION_CLOSE.match(bare):
                depth -= 1
            if keep_places:
                out.append(" " * len(line))
            continue
        m = _REGION_OPEN.match(bare)
        if m and m["kind"].lower() == "omit" and ALL_OUTPUTS in {
                n.strip().lower() for n in re.split(r"[,\s]+", m["names"])}:
            depth = 1
            if keep_places:
                out.append(" " * len(line))
            continue
        out.append(line)
    return "\n".join(out)


# The full-line casting tag (docs/audiobook-pipeline-design.md §5.3):
# `[Voice: key | stability=0.6 | speed=0.95]`. Plain text on every road
# exactly like [Omit:] — it goes to the Doc tabs so the pull round trip
# survives — and stripped from every READER output here. The audio
# export consumes it (audio.py); the ebook reads one thing from it, which
# paragraphs are the narrator's (mark_narration).
VOICE_LINE = re.compile(r"^\[Voice:\s*(?P<body>[^\]]*)\]\s*$", re.IGNORECASE)


def strip_voice_lines(text: str) -> str:
    return "\n".join(line for line in text.split("\n")
                     if not VOICE_LINE.match(line))


# The voice key that tells the frame story: the one who says what the
# listeners did between the speeches.
NARRATOR_VOICE = "narrator"


def mark_narration(text: str) -> str:
    """The voice lines go, as in strip_voice_lines, and what the narrator
    says is wrapped as `authorlm-narration` so an ebook can set the frame
    story apart from the speech around it (epub.css). A reader has no
    voice to hear the change by. The narrator's part runs from its voice
    line to the next voice line or heading; a part with no words left
    (its lines were for the audiobook only) leaves nothing."""
    out: list[str] = []
    held: list[str] | None = None  # the narrator's lines, while they run

    def close() -> None:
        nonlocal held
        if held is not None and any(line.strip() for line in held):
            while held and not held[-1].strip():
                held.pop()
            out.extend(["::: authorlm-narration", *held, ":::", ""])
        held = None

    for line in text.split("\n"):
        voice = VOICE_LINE.match(line)
        if voice:
            close()
            key = voice.group("body").split("|")[0].strip().lower()
            if key == NARRATOR_VOICE:
                held = [""]
            continue
        if held is not None and (line.startswith("#")
                                 or re.match(r"^\[\^[^\]]+\]:", line)):
            close()  # a heading or a note's text is nobody's speech
        (out if held is None else held).append(line)
    close()
    return "\n".join(out)


# The full-line signature tag: `[Signature: _assets/signature.png]`.
# Plain text on every road like [Voice:] and [Illustration:] — it stays
# in the file and on the Doc tabs — and expanded for the reader outputs
# alone (resolve_signatures): the image, the author's name, the export
# date. The audio-clean build drops it; nothing is read aloud.
SIGNATURE_LINE = re.compile(
    r"^\[Signature:\s*(?P<uri>[^\]]*)\]\s*$", re.IGNORECASE)
SIGNATURE_WIDTH = "40%"


def signature_path(uri: str, root: Path) -> Path:
    """The image a signature uri names: absolute, `~/`, or relative to
    the manuscript root. Empty or missing is a fault — a signature that
    silently vanished would read as an unsigned copy."""
    uri = uri.strip()
    if not uri:
        raise RuntimeError("[Signature:] names no image — give it a path "
                           "(absolute, ~/, or relative to the manuscript)")
    path = Path(uri).expanduser()
    if not path.is_absolute():
        path = root / path
    if not path.is_file():
        raise RuntimeError(f"[Signature: {uri}] — no such image at {path}")
    return path


def resolve_signatures(text: str, root: Path, author: str,
                       outputs: frozenset[str] | set[str],
                       when: date | None = None) -> str:
    """Expand every `[Signature: uri]` line for one build: the image at
    about two inches (SIGNATURE_WIDTH of the text width, left-aligned,
    empty alt so pandoc makes no figure and no caption), then the
    author's name, then the export date (`25 October 2026`). An audio
    build drops the line. The image is checked here, never later: a
    missing file raises naming the uri."""
    out: list[str] = []
    stamp = (when or date.today()).strftime("%-d %B %Y")
    for line in text.split("\n"):
        m = SIGNATURE_LINE.match(line)
        if not m:
            out.append(line)
            continue
        if "audio" in outputs:
            continue
        path = signature_path(m.group("uri"), root)
        if not author:
            raise RuntimeError(
                "[Signature:] needs the author's name — set it with "
                "'authorlm manuscript set --author'")
        uri = m.group("uri").strip()
        src = uri if (not Path(uri).is_absolute()
                      and not uri.startswith("~")) else str(path)
        out.extend(["", f"![]({src}){{width={SIGNATURE_WIDTH}}}", "",
                    author, "", stamp, ""])
    return "\n".join(out)


def publish_outputs(fmt: str, variant: str) -> frozenset[str]:
    """The output names a build answers to: its format, plus `audio`
    when the build IS the audio-clean markdown (`fmt=md` with
    `variant=stripped`). Illustration stripping is independent — a
    stripped PDF/DOCX/EPUB/Doc still drops plates — but must not inherit
    audio region membership or the display-math drop: a leftover
    `variant=stripped` in export settings would otherwise silently gut
    equations and `[Omit: audio]` passages from every print build."""
    names = {fmt}
    if fmt == "md" and variant == "stripped":
        names.add("audio")
    return frozenset(names)


def resolve_regions(text: str, outputs: frozenset[str] | set[str],
                    where: str = "") -> str:
    """Apply the full-line region tags for one build.

        [Omit: audio, epub]  …  [/Omit]   dropped from the named outputs
        [Omit: all]          …  [/Omit]   dropped from every output
        [Only: audio]        …  [/Only]   kept for the named outputs only

    Same grammar as [Illustration: …]: plain text on every road (Obsidian,
    the Doc bridge, pandoc), resolved here alone. Regions nest — an
    `[Only:]` inside an `[Omit:]` is the audio substitution pattern
    (docs/math-and-physics-guidelines.md §5): the inner Only re-includes
    its body for the named outputs even when an outer Omit would drop
    them. `all` is Omit's alone and stands for every name in OUTPUTS, so
    a region meant for no reader need not be kept in step with that list;
    an `[Only: all]` would be untagged text and is a fault. The tag lines
    themselves never reach a reader. A structural
    fault — an unknown output name, a stray or unmatched close, an
    unclosed region — raises, naming the line: a typo must never
    silently include or exclude a passage."""
    wanted = set(outputs)
    # (kind, allows): Only stores hit; Omit stores not-hit.
    stack: list[tuple[str, bool]] = []
    kept: list[str] = []
    prefix = f"{where}:" if where else "line "

    def _line_kept() -> bool:
        # Walk outside-in. Omit that hits this build hides; Only then
        # resets visibility to its own hit — so Only-inside-Omit can
        # substitute a spoken paraphrase without the conjunctive
        # all()-of-frames rule deleting both halves.
        visible = True
        for kind, allows in stack:
            if kind == "only":
                visible = allows
            elif not allows:
                visible = False
        return visible

    for lineno, line in enumerate(text.split("\n"), 1):
        m = _REGION_OPEN.match(line)
        if m:
            kind = m.group("kind").lower()
            names = {n.strip().lower()
                     for n in re.split(r"[,\s]+", m.group("names")) if n.strip()}
            if ALL_OUTPUTS in names:
                if kind == "only":
                    raise ValueError(
                        f"{prefix}{lineno}: [Only: {ALL_OUTPUTS}] is "
                        f"untagged text — '{ALL_OUTPUTS}' belongs to "
                        f"[Omit:] alone")
                names = (names - {ALL_OUTPUTS}) | set(OUTPUTS)
            unknown = sorted(names - set(OUTPUTS))
            if unknown or not names:
                raise ValueError(
                    f"{prefix}{lineno}: [{kind.title()}:] names "
                    f"{'no output' if not names else 'unknown output ' + ', '.join(unknown)}"
                    f" (one of: {', '.join(OUTPUTS)}"
                    f"{', ' + ALL_OUTPUTS if kind == 'omit' else ''})")
            hit = bool(names & wanted)
            stack.append((kind, hit if kind == "only" else not hit))
            continue
        m = _REGION_CLOSE.match(line)
        if m:
            kind = m.group("kind").lower()
            if not stack or stack[-1][0] != kind:
                raise ValueError(
                    f"{prefix}{lineno}: [/{kind.title()}] closes nothing"
                    + (f" (open region is [{stack[-1][0].title()}:])"
                       if stack else ""))
            stack.pop()
            continue
        if _line_kept():
            kept.append(line)
    if stack:
        raise ValueError(
            f"{prefix}end of file: [{stack[-1][0].title()}:] never closed")
    return "\n".join(kept)


def strip_display_math(text: str, where: str = "") -> str:
    """Drop display equations ($$ … $$, single-line by convention, or a
    multi-line block opened and closed by a lone $$) — the audio default:
    an equation read aloud by a synthetic voice is noise. Inline math
    stays; the style guide keeps it to what a voice can say.

    Malformed display math refuses by file and line (same posture as
    resolve_regions / docs/math-and-physics-guidelines.md §6): an unclosed
    block, or a line that starts with $$ but is neither a lone opener nor
    a single-line $$…$$, must never silently eat the rest of the essay.
    Before this guard, `$$\\nE=mc^2` with no closer (or a prose line like
    `$$100 was the price.`) dropped every following paragraph from the
    audio-clean export with no error."""
    out: list[str] = []
    in_block = False
    prefix = f"{where}:" if where else "line "
    for lineno, line in enumerate(text.split("\n"), 1):
        s = line.strip()
        if in_block:
            if "$$" in s:
                in_block = False
            continue
        if s == "$$":
            in_block = True
            continue
        if s.startswith("$$") and s.endswith("$$") and len(s) > 2:
            continue  # single-line $$…$$
        if s.startswith("$$"):
            raise ValueError(
                f"{prefix}{lineno}: display math must be a lone $$ "
                f"or a single-line $$…$$")
        out.append(line)
    if in_block:
        raise ValueError(
            f"{prefix}end of file: display math ($$) never closed")
    return "\n".join(out)


def combined_markdown(manuscript: dict) -> tuple[str, list[str], list[str]]:
    """(combined text, ordered file names, files missing from toc.toml).

    Pure concatenation of the normalized content files in reading order —
    no added headings or separators; the combination is mechanical, the
    prose stays exactly the author's. Footnote labels alone are
    namespaced per file (footnote_prefixes): they are only file-unique
    in the sources, and pandoc would bind colliding labels to one
    definition across essays. Region tags resolve for the `doc` output."""
    def strip_media(text: str, name: str) -> str:
        return strip_for_book(text, name)[0]

    files = read_manuscript_files(Path(manuscript["path"]))
    order, unlisted = reading_order(files)
    tokens = footnote_prefixes(order)
    parts = [namespace_footnotes(
        normalize_markdown(strip_voice_lines(strip_media(resolve_regions(
            normalize_markdown(files[name]), {"doc"}, name), name))).rstrip("\n"),
        tokens[name])
        for name in order]
    text = "\n\n".join(part for part in parts if part)
    return (text + "\n" if text else ""), order, unlisted


DOCX_MIME = ("application/vnd.openxmlformats-officedocument"
             ".wordprocessingml.document")


def build_docx(manuscript: dict, md_path: Path, out_path: Path,
               settings: dict) -> None:
    """pandoc markdown → DOCX for the manuscript: images resolve from the
    manuscript root, author and copyright ride as document properties,
    no title block (title.md leads as front matter)."""
    import subprocess

    root = Path(manuscript["path"])
    command = ["pandoc", str(md_path), "-o", str(out_path),
               "--from", "markdown+smart", "--standalone",
               "--resource-path", str(root)]
    author = manuscript.get("author", "").strip()
    owner = manuscript.get("copyright_owner", "").strip()
    if author:
        command += ["--metadata", f"author={author}"]
    if owner:
        command += ["--metadata",
                    f"subject=Copyright © {date.today().year} {owner}"]
    if settings.get("reference_docx"):
        command += ["--reference-doc", settings["reference_docx"]]
    proc = subprocess.run(command, cwd=root, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"pandoc failed: {proc.stderr.strip()[:400]}")


def write_combined_export(manuscript: dict, title: str | None = None,
                          stale: str | None = None) -> dict:
    """Write the publishable markdown (illustrations embedded per the
    export settings, regions resolved for the `doc` output) to _exports/
    under `title`, the manuscript's name by default. `stale` is the file
    name the last export left: when the name changed, that file and its
    DOCX go. Remembering the name is the caller's
    (`drive_upload.export_manuscript`)."""
    settings = load_settings(manuscript)
    text, order, warnings = publish_markdown(
        manuscript, settings["variant"] or "images", fmt="doc")
    if not order:
        raise LookupError("the manuscript has no content files to combine")
    _, unlisted = reading_order(read_manuscript_files(Path(manuscript["path"])))
    doc_title = title or manuscript["name"]
    export_dir = Path(manuscript["path"]) / EXPORT_DIR
    export_dir.mkdir(exist_ok=True)
    path = export_dir / export_filename(doc_title)

    if stale and stale != path.name:
        (export_dir / stale).unlink(missing_ok=True)
        (export_dir / stale).with_suffix(".docx").unlink(missing_ok=True)
    path.write_text(text, encoding="utf-8")
    return {"path": str(path), "files": order, "unlisted": unlisted,
            "warnings": warnings, "doc_title": doc_title}


# ------------------------------------------------ publishing (docx / epub / pdf)

SETTINGS_KEYS = {
    "title": "book title (metadata + output filename); default: the "
             "manuscript name",
    "variant": "illustration handling: images (embed picked candidates) | "
               "slots (keep [Illustration: …] tags as production notes) | "
               "stripped (remove tags; with `export md`, also the "
               "audio-clean build — regions and display-math drop)",
    "language": "publication language code (epub metadata), default en",
    "reference_docx": "path to a pandoc reference .docx for Word styling "
                      "(fonts, margins); empty = pandoc defaults",
    "cover_image": "path to an epub cover image; empty = no cover",
    "description": "one or two sentences a store or a reader's library "
                   "shows for the book (epub metadata); empty = none",
    "picture_paper": "'white' takes the tinted paper out of an ebook's "
                     "pictures so they meld into a white page (for "
                     "engravings; the picture files are untouched); "
                     "empty = pictures as drawn",
    "pdf_engine": "pandoc --pdf-engine for pdf export, default xelatex "
                  "(pdflatex cannot set the manuscript's unicode)",
    "pdf_font": "main font for pdf export (a wide-coverage face such as "
                "'STIX Two Text'); empty = pandoc/LaTeX default",
    "pdf_mathfont": "math font for pdf export (unicode-math), default "
                    "'STIX Two Math' — the companion of STIX Two Text; "
                    "empty = LaTeX default",
    "continuation_level": "heading level (1-6) at or below which a file "
                          "continues the essay before it: a file whose "
                          "first heading is this deep or deeper gets no "
                          "page break and joins the previous audiobook "
                          "chapter; empty = every file starts anew",
    "contact": "the title page's contact block for --publishing-format "
               "shunn, lines separated by ' | ' (name | street | city | "
               "phone | email); empty = the author's name alone",
    "surname": "surname in a publishing format's running header; "
               "default: the last word of the manuscript's author",
    "short_title": "short title in a publishing format's running header; "
                   "default: the title",
    "publishing_format": "the manuscript's own publishing format (a name "
                         "from 'publication/formats', e.g. resume): docx "
                         "and pdf exports use it without the flag, and doc "
                         "push sets each Doc tab in it; empty = none",
    "contents_show_subheadings": "true | false: whether an ebook's "
                                 "contents list (the contents page and "
                                 "the reading device's own menu) names the "
                                 "headings inside a chapter; false lists "
                                 "level-1 headings only; default true",
    "doc_template": "id of the Google Doc whose blank tabs carry the page "
                    "number and the diagonal mark of a watermarked Google "
                    "Doc export; 'export doc-template' makes it; empty = "
                    "those tabs get the watermark in the footer only",
}
_SETTINGS_DEFAULTS = {"title": "", "variant": "images",
                      "language": "en", "reference_docx": "",
                      "cover_image": "", "description": "",
                      "picture_paper": "",
                      "pdf_engine": "xelatex",
                      "pdf_font": "", "pdf_mathfont": "STIX Two Math",
                      "continuation_level": "", "contact": "",
                      "surname": "", "short_title": "",
                      "doc_template": "", "publishing_format": "",
                      "contents_show_subheadings": "true"}


def contents_show_subheadings(manuscript: dict) -> bool:
    """Whether an ebook's contents list names the headings inside a
    chapter (the manuscript's contents_show_subheadings setting)."""
    return str(load_settings(manuscript)[
        "contents_show_subheadings"]).strip().lower() != "false"


def continuation_level(manuscript: dict) -> int | None:
    """The manuscript's continuation_level setting as a number, or None."""
    value = str(load_settings(manuscript)["continuation_level"]).strip()
    return int(value) if value else None


def _settings_path(manuscript: dict) -> Path:
    return Path(manuscript["path"]) / EXPORT_DIR / "settings.toml"


def _toml_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def load_settings(manuscript: dict) -> dict:
    """Per-manuscript export settings: _exports/settings.toml over
    defaults. Deterministic tooling — the file is the state, and the
    author may edit it directly."""
    import tomllib

    settings = dict(_SETTINGS_DEFAULTS)
    path = _settings_path(manuscript)
    if path.exists():
        loaded = tomllib.loads(path.read_text(encoding="utf-8"))
        for key, value in loaded.items():
            if key in settings:
                settings[key] = str(value)
    return settings


def set_setting(manuscript: dict, key: str, value: str) -> dict:
    if key not in SETTINGS_KEYS:
        raise LookupError(
            f"unknown export setting '{key}' (one of: "
            f"{', '.join(sorted(SETTINGS_KEYS))})")
    if key == "variant" and value not in ("images", "slots", "stripped"):
        raise ValueError("variant must be images | slots | stripped")
    if key == "continuation_level" and value.strip() not in (
            "", "1", "2", "3", "4", "5", "6"):
        raise ValueError("continuation_level must be a heading level "
                         "1-6, or empty to turn it off")
    if key == "contents_show_subheadings":
        value = value.strip().lower()
        if value not in ("true", "false"):
            raise ValueError("contents_show_subheadings must be true or "
                             "false")
    if key == "publishing_format" and value.strip():
        from . import publishing_format as pubfmt
        value = pubfmt.load(value.strip().lower())["name"]
    settings = load_settings(manuscript)
    settings[key] = value
    path = _settings_path(manuscript)
    path.parent.mkdir(exist_ok=True)
    lines = ["# AuthorLM export settings — 'authorlm export set <key> "
             "<value>', or edit directly."]
    for name in _SETTINGS_DEFAULTS:
        lines.append(f'{name} = "{_toml_escape(settings[name])}"')
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return settings


@dataclass(frozen=True, slots=True)
class DocPage:
    """One file of an export as a Google Doc tab: its markdown, its title,
    and the file whose tab it sits under."""
    name: str
    title: str
    parent: str | None
    text: str


@dataclass(frozen=True, slots=True)
class AddedPage:
    """`--page PATH[:WHERE=FILE]`: a page the selection does not have."""
    path: str
    where: str = "first"          # first | before | after | for
    anchor: str | None = None


# Opens each file in the build made for a Google Doc (`doc_tabs` cuts the
# import there); followed by the file's number, four digits.
PAGE_MARK = "AUTHORLMPAGE"


def parse_page(spec: str) -> AddedPage:
    path, _, place = spec.strip().partition(":")
    where, _, anchor = place.partition("=")
    if not path or (place and (where not in ("before", "after", "for")
                               or not anchor)):
        raise ValueError(f"--page '{spec}': write PATH, or PATH:after=FILE, "
                         "PATH:before=FILE or PATH:for=FILE")
    dot_md = lambda s: s if s.endswith(".md") else s + ".md"
    path = path.removeprefix("./")
    return (AddedPage(dot_md(path), where, dot_md(anchor)) if place
            else AddedPage(dot_md(path)))


def one_off_text(root: Path, file: str) -> str | None:
    """A markdown file under the manuscript root that observation does not
    see (an excerpt in _drafts/), or None."""
    path = (root / file).resolve()
    if path.is_file() and path.suffix == ".md" and root.resolve() in path.parents:
        return path.read_text(encoding="utf-8")
    return None


def page_title(text: str) -> str:
    """The name of a page's tab: its own first heading, in plain text, or
    its opening words. Never a file name or a label of ours: Google's
    phone view prints tab names as headings inside the text."""
    line = title_of(text) or next(
        (s for s in text.split("\n") if re.match(r"\s*[^\W_]", s)), "")
    line = re.sub(r"\[\^[^\]]*\]|\{[#.][^}]*\}", "", line)
    line = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", line)
    line = re.sub(r"(\*\*|__|\*|`|(?<!\w)_|_(?!\w))", "", line)
    line = " ".join(re.sub(r"\\(.)", r"\1", line).split())
    if len(line) > 100:
        line = line[:100].rsplit(" ", 1)[0] + "…"
    return line


def publish_markdown(manuscript: dict, variant: str,
                     only: list[str] | None = None,
                     semantic_sections: bool = False,
                     fmt: str = "md",
                     extra: dict[str, str] | None = None,
                     ) -> tuple[str, list[str], list[str]]:
    """The publishable single-file markdown: `publish_pages`, joined.
    Returns (text, order, warnings)."""
    pages, order, warnings = publish_pages(
        manuscript, variant, only, semantic_sections, fmt, extra)
    return joined_pages(pages), order, warnings


PAGE_BREAK = ('```{=openxml}\n<w:p><w:r><w:br w:type="page"/></w:r></w:p>\n```')
_FIRST_H1 = re.compile(r"^# +(.*)$", re.MULTILINE)


def unprinted_heading(text: str, style: str) -> str:
    """A Word file's page whose heading is not printed as a title (the
    toc.toml `heading` setting, `structure.heading_styles`): "hidden"
    drops the file's first level-1 heading, "plain" sets its words as an
    ordinary paragraph. The page still starts on a new page, which the
    heading used to bring."""
    m = _FIRST_H1.search(text)
    if not m:
        return text
    words = re.sub(r"^\*\*(.*)\*\*$", r"\1", m.group(1).strip())
    put = PAGE_BREAK + (f"\n\n{words}" if style == "plain" else "")
    return text[:m.start()] + put + text[m.end():]


def joined_pages(pages: list[DocPage]) -> str:
    combined = "\n\n".join(page.text for page in pages)
    return combined + "\n" if combined else ""


def publish_pages(manuscript: dict, variant: str,
                  only: list[str] | None = None,
                  semantic_sections: bool = False,
                  fmt: str = "md",
                  extra: dict[str, str] | None = None,
                  added: list[AddedPage] | None = None,
                  ) -> tuple[list[DocPage], list[str], list[str]]:
    """The publishable markdown of each file, with illustration slots
    resolved per the variant and [Omit:]/[Only:] regions resolved for
    the build's outputs (publish_outputs(fmt, variant)); an audio build
    also drops display math. `semantic_sections` wraps each source file
    with format-neutral Pandoc roles; plain Markdown exports remain wrapper-free.
    `only` narrows it to the named chapters and their TOC descendants —
    a part of the book, built exactly like the whole. `extra` adds files
    observation does not see (a one-off excerpt under _drafts/) so that
    `only` can name them. `added` places pages the selection does not
    have. An empty file has no page: its children move up to its parent.
    Returns (pages, order, warnings)."""
    from .illus import (ILLUS_DIR, capture_embeds, load_prompts, parse_tag,
                        slot_candidates, slot_key)
    from .epub_finish import alt_attribute

    root = Path(manuscript["path"])
    files = read_manuscript_files(root)
    if extra:
        files.update(extra)
    if only:
        order = select_chapters(files, only)
    else:
        order, _unlisted = reading_order(files)
    parents = selection_parents(files, order)
    for page in added or []:
        if page.path in order:
            raise ValueError(f"--page {page.path}: the export already has it")
        if page.path not in files:
            text = one_off_text(root, page.path)
            if text is None:
                raise LookupError(f"--page {page.path}: no such markdown file "
                                  "in the manuscript folder")
            files[page.path] = text
        if page.anchor is not None and page.anchor not in order:
            raise LookupError(f"--page {page.path}: '{page.anchor}' is not in "
                              f"this export (it has: {', '.join(order)})")
        place_page(order, parents, page.path, page.where, page.anchor)
    from .structure import (TOC_FILENAME, heading_styles, matter_map,
                            tab_titles)

    matter = matter_map(files)
    named = tab_titles(files.get(TOC_FILENAME) or "")
    headings = heading_styles(files.get(TOC_FILENAME) or "")
    level = continuation_level(manuscript)
    outputs = publish_outputs(fmt, variant)
    author = (manuscript.get("author") or "").strip() or (
        manuscript.get("copyright_owner") or "").strip()
    warnings: list[str] = []
    pages: list[DocPage] = []
    tokens = footnote_prefixes(order)
    for name in order:
        if is_placeholder(files[name]):
            # A mid-rewrite essay used to disappear from the exported
            # book in SILENCE (the `if text:` below dropped the empty
            # file). The marker must never reach a reader either, so it
            # is still omitted — but named.
            warnings.append(f"{name}: mid-rewrite (a writeup is open) — "
                            "omitted from the export")
            continue
        text = resolve_regions(normalize_markdown(files[name]), outputs, name)
        # Clip, Collage and Montage tags are podcast-only (docs/video-clips-design.md
        # §6): the tag lines go, every word of prose stays.
        text, _media_tags = strip_for_book(text, name)
        text = (mark_narration(text) if fmt == "epub"
                else strip_voice_lines(text))
        text = resolve_signatures(text, root, author, outputs)
        # An unresolved [Footnote: …] or [Explain: …] tag never reaches
        # a reader: a shorthand instruction inside a sentence reads as
        # damage, and a reviewer cannot act on it (footnote-directive
        # design §6). Stripped and named, never kept as a production
        # note the way an illustration slot is.
        text, unresolved = directive_tags.strip_tags(text)
        for tag in unresolved:
            warnings.append(f"{name}: unresolved [{tag['kind'].title()}: "
                            f"{tag['gist'][:60]}] stripped — draft it in "
                            f"chat and '{tag['kind']} apply'")
        if "audio" in outputs:
            text = strip_display_math(text, name)
        text = normalize_markdown(text).rstrip("\n")
        if variant != "slots":
            raw = (root / name).read_text(encoding="utf-8")
            picks = capture_embeds(raw)
            described = load_prompts(root) if fmt == "epub" else {}
            lines: list[str] = []
            for line in text.split("\n"):
                tag = parse_tag(line)
                if not tag:
                    lines.append(line)
                    continue
                if variant == "stripped":
                    continue
                key = slot_key(tag)
                target = picks.get(key) if key else None
                if target and not (root / ILLUS_DIR / target).exists():
                    target = None
                if target is None:
                    cands = slot_candidates(root, key)
                    target = cands[-1]["name"] if cands else None
                if target is None:
                    warnings.append(
                        f"{name}: unrendered slot kept as a note — "
                        f"[Illustration: {tag['prompt'][:60]}]")
                    lines.append(line)
                else:
                    caption = tag.get("caption") or ""
                    # A caption is the picture's alt text already; without
                    # one an ebook says the tag's `alt:` words, whole, or
                    # failing those the description's first sentence.
                    alt = ""
                    if fmt == "epub" and not caption:
                        alt = alt_attribute(
                            tag.get("alt") or described.get(tag.get("ref") or "")
                            or tag["prompt"], whole=bool(tag.get("alt")))
                    # `size:` is the picture's width in an ebook, as a
                    # share of the page width: the one measure every
                    # reading system honours, Kindle included.
                    if fmt == "epub" and tag.get("bad_size") is not None:
                        warnings.append(
                            f"{name}: picture size '{tag['bad_size']}' is "
                            "not a share of the page width from 10% to "
                            "100% (write 'size: 60%'); the picture is set "
                            "full width")
                    if fmt == "epub" and tag.get("size"):
                        width = f"width={tag['size']}"
                        alt = (f"{alt[:-1]} {width}}}" if alt
                               else f"{{{width}}}")
                    lines.append(f"![{caption}]({ILLUS_DIR}/{target}){alt}")
            text = normalize_markdown("\n".join(lines)).rstrip("\n")
        if text:
            title = named.get(name) or page_title(text)
            # Google wants every tab title unique: a heading another page
            # already has gets its file's name beside it.
            if title in {p.title for p in pages}:
                title = f"{title} ({Path(name).stem})"
            text = namespace_footnotes(text, tokens[name])
            if fmt == "docx" and name in headings:
                text = unprinted_heading(text, headings[name])
            if semantic_sections:
                role = ("authorlm-title-page" if name == "title.md"
                        else "authorlm-essay")
                if is_continuation(name, files[name], level):
                    role += " .authorlm-continuation"
                if name in headings:
                    role += f" .authorlm-heading-{headings[name]}"
                text = (f"::: {{.authorlm-file .{role} "
                        f".authorlm-matter-{matter.get(name, 'main')}}}\n"
                        f"{text}\n:::")
            parent, have = parents[name], {p.name for p in pages}
            while parent is not None and parent not in have:
                parent = parents[parent]
            pages.append(DocPage(name, title, parent, text))
    return pages, order, warnings


def check_manuscript(manuscript: dict) -> list[str]:
    """Pre-export lint, as 'file: what' lines. Every content file's
    region tags must resolve for every output, and every math span must
    convert through pandoc's TeX reader — the one EPUB (MathML), DOCX
    and the export Doc (Word equations) all depend on; what it refuses
    is outside the portable subset (docs/math-and-physics-guidelines.md
    §2). A PDF would still build such an equation, which is exactly why
    the check exists."""
    import os
    import shutil
    import subprocess

    files = read_manuscript_files(Path(manuscript["path"]))
    order, _unlisted = reading_order(files)
    problems: list[str] = []
    have_pandoc = shutil.which("pandoc") is not None
    if not have_pandoc:
        problems.append("pandoc is not installed — math spans unchecked "
                        "(brew install pandoc)")
    for name in order:
        text = normalize_markdown(files[name])
        for output in OUTPUTS:
            try:
                resolve_regions(text, {output}, name)
            except ValueError as err:
                problems.append(str(err))
                break
        # Clip, Collage and Montage structure (docs/video-clips-design.md §8i).
        items, media_problems = media_scan(text)
        problems.extend(f"{name}: {p}" for p in media_problems)
        problems.extend(f"{name}:{it['line']}: {e}" for it in items
                        for e in it["errors"])
        # Display-math structure is independent of output: an unclosed
        # $$ would silently truncate the audio-clean export, so the
        # check refuses it the same way it refuses a stray [/Omit].
        try:
            strip_display_math(text, name)
        except ValueError as err:
            problems.append(str(err))
        if have_pandoc and "$" in text:
            proc = subprocess.run(
                ["pandoc", "-f", "markdown+smart+footnotes", "-t", "html",
                 "--mathml", "-o", os.devnull],
                input=text, capture_output=True, text=True)
            for chunk in proc.stderr.split("Could not convert TeX math")[1:]:
                tex = " ".join(chunk.split(", rendering as TeX")[0].split())
                problems.append(f"{name}: math outside the portable subset "
                                f"— {tex[:90]}")
    return problems


def selection_slug(order: list[str]) -> str:
    """Filename tag for a chapter selection — stems joined so a part-build
    never overwrites the whole-book artifacts or another part-build.

    Short selections stay fully readable. When the join would exceed the
    filename budget, keep a readable head and append a content digest so
    distinct selections (same first three stems, or long stems truncated
    to the same prefix) cannot collide."""
    stems = [Path(name).stem for name in order]
    full = "+".join(stems)
    if len(full) <= 60:
        return full
    digest = hashlib.sha256(full.encode("utf-8")).hexdigest()[:8]
    suffix = f"+more-{digest}" if len(stems) > 3 else f"-{digest}"
    budget = 60 - len(suffix)
    head = ("+".join(stems[:3]) if len(stems) > 3 else full)[:budget]
    return head.rstrip("+") + suffix


# ------------------------------------------------ the book profile (print interior)

PDF_PROFILES = ("review", "print", "book")

# KDP paperback interior: the INSIDE margin minimum grows with the page
# count (the gutter the binding eats); outside/top/bottom minimum is
# 0.25in without bleed, 0.375in with. Values in inches.
KDP_GUTTER = ((150, 0.375), (300, 0.5), (500, 0.625), (700, 0.75),
              (828, 0.875))
KDP_MIN_PAGES, KDP_MAX_PAGES = 24, 828
BLEED_IN = 0.125


def kdp_gutter(pages: int | None) -> float:
    """The inside-margin minimum for a page count; an unknown count
    assumes the 151–300 band (this manuscript's size) and the export
    says so."""
    if pages is None:
        return 0.5
    for limit, gutter in KDP_GUTTER:
        if pages <= limit:
            return gutter
    return KDP_GUTTER[-1][1]


def book_geometry(trim_width: float, trim_height: float, bleed: bool,
                  pages: int | None) -> str:
    """The geometry-package options for a print interior at this trim.
    Inside = KDP gutter + 0.375in of breathing room; outside 0.625in;
    top/bottom 0.75in (the running head and folio live inside them).
    With bleed the page grows 0.125in on the three outer sides and the
    outer margins grow with it, so the type area stays put."""
    extra = BLEED_IN if bleed else 0.0
    inner = kdp_gutter(pages) + 0.375
    return (f"paperwidth={trim_width + extra:g}in,"
            f"paperheight={trim_height + 2 * extra:g}in,"
            f"inner={inner:g}in,outer={0.625 + extra:g}in,"
            f"top={0.75 + extra:g}in,bottom={0.75 + extra:g}in,"
            f"headsep=0.2in,footskip=0.4in")


def pdf_page_count(path: Path) -> int | None:
    try:
        from pypdf import PdfReader
        return len(PdfReader(str(path)).pages)
    except Exception:  # noqa: BLE001 — a count we cannot read is None
        return None


def _latex_escape(text: str) -> str:
    table = {"\\": r"\textbackslash{}", "{": r"\{", "}": r"\}",
             "%": r"\%", "$": r"\$", "#": r"\#", "&": r"\&", "_": r"\_",
             "~": r"\textasciitilde{}", "^": r"\textasciicircum{}"}
    return "".join(table.get(ch, ch) for ch in text)


# KDP's standard paperback trim sizes, inches (width, height). A custom
# size inside the accepted range still builds; the export only warns
# that it is off the standard list, because a standard size is what
# keeps the print run cheapest and the cover template available.
KDP_TRIM_SIZES = (
    (5, 8), (5.06, 7.81), (5.25, 8), (5.5, 8.5), (6, 9), (6.14, 9.21),
    (6.69, 9.61), (7, 10), (7.44, 9.69), (7.5, 9.25), (8, 10),
    (8.25, 6), (8.25, 8.25), (8.5, 8.5), (8.5, 11), (8.27, 11.69),
)


def kdp_checks(manuscript: dict, pages: int | None) -> list[str]:
    """What KDP will ask for that the build cannot supply on its own.
    Warnings, never refusals: the book still builds."""
    notes: list[str] = []
    trim = (float(manuscript.get("trim_width") or 0),
            float(manuscript.get("trim_height") or 0))
    if not any(abs(trim[0] - w) < 0.005 and abs(trim[1] - h) < 0.005
               for w, h in KDP_TRIM_SIZES):
        notes.append(f"trim {trim[0]:g}x{trim[1]:g}in is not a standard "
                     "KDP size — custom sizes print, but cover templates "
                     "and expanded distribution favour the standard list")
    if not manuscript.get("paperback_isbn"):
        notes.append("no paperback ISBN on the manuscript — KDP assigns a "
                     "free one at upload, or set --paperback-isbn to use "
                     "your own (it then belongs on the copyright page)")
    if pages is None:
        notes.append("page count unreadable — gutter assumed for 151–300 "
                     "pages; check it against the finished PDF")
    elif pages < KDP_MIN_PAGES:
        notes.append(f"{pages} pages — KDP needs at least {KDP_MIN_PAGES}")
    elif pages > KDP_MAX_PAGES:
        notes.append(f"{pages} pages — over KDP's {KDP_MAX_PAGES}-page "
                     "maximum for this trim")
    return notes


def export_published(db: Database, manuscript: dict, fmt: str,
                     variant: str | None = None,
                     only: list[str] | None = None,
                     print_ready: bool = False,
                     profile: str | None = None,
                     file: str | None = None,
                     notice: str | None = None,
                     watermark: str | None = None,
                     docx_format: str | None = None,
                     publishing_format: str | None = None,
                     added: list[AddedPage] | None = None,
                     doc_build: Path | None = None) -> dict:
    """Publishing export: write the publishable markdown to _exports/
    and, for docx/epub/pdf, convert it locally with pandoc — images
    embed from _illustrations/, no Doc or Drive involved.

    `only` builds just the named chapters (with their TOC descendants)
    into separately-named files alongside the full-book export.

    `file` builds exactly one manuscript file on its own, TOC or no TOC
    (the papers road, nagarkar/authorllm#192): the same pipeline and
    settings as the book, output named by the file's stem, titled by
    its stem rather than the book. A standalone file carries its own
    title line, so no book title is prepended. Exclusive with `only`.
    `file` may also name a markdown file observation does not see, such
    as a one-off excerpt in _drafts/: it is built, never collected.

    `notice` adds a recipient-specific line to a review PDF ("provided to
    X solely for ...") on the notice page and in every page footer,
    beside the standard confidential wording.

    `watermark` (docx, or a review PDF) draws that text faint and
    diagonal behind every page and repeats it in the page footer.
    `docx_format` ("font=...; size=...; line-spacing=...", docx only)
    restyles the Word file (`docx_style`). Neither given: the docx is
    pandoc's output, untouched (nagarkar/authorllm#469).

    `publishing_format` names a stylesheet (`publishing_format`, e.g.
    "shunn", "chicago") laid over a docx, an epub or a print PDF; its
    output file carries the format's name, so it never overwrites the
    plain export. `docx_format` keys win over the stylesheet's.

    `added` puts pages the selection does not have where they are asked
    for (`--page`), each a section like any other.

    `doc_build` (docx only) is a folder for a second .docx made for a
    Google Doc with a tab per file (`doc_tabs`): the same build with a
    marker paragraph before each file, no page marks, and after the last
    marker the diagonal mark as a picture. The result then has `doc_pages`
    and, for more than one page, `doc_build`. An export in a publishing
    format has neither: it is one continuous manuscript, with its own
    title page and page-numbered header, and stays one tab.

    PDF profiles: `review` (default — notice page, footer, watermark),
    `print` (the same page, review marks off; `print_ready=True`), and
    `book` — a print interior at the manuscript's trim size, built for
    KDP: book class, mirrored margins with the gutter chosen from the
    page count (two passes when it changes the band), running heads,
    captions under the plates, no review marks. The book profile
    refuses without a trim size: it is the one number nothing can
    default."""
    import shutil
    import subprocess

    if print_ready and fmt != "pdf":
        raise ValueError("--print-ready is only valid for PDF exports")
    if file and only:
        raise ValueError("--file and --chapters are exclusive")
    if file and added:
        raise ValueError("--file builds one file on its own; --page goes with "
                         "--chapters or the whole book")
    notice = (notice or "").strip()
    if notice and (fmt != "pdf" or print_ready or profile == "book"):
        raise ValueError("--notice is only valid for a review PDF "
                         "(not with --print-ready or --profile book)")
    watermark = (watermark or "").strip()
    if watermark and not (fmt == "docx" or (
            fmt == "pdf" and not print_ready and profile in (None, "review"))):
        raise ValueError("--watermark is only valid for docx or a review "
                         "PDF (not with --print-ready or --profile book)")
    parsed_format = None
    if docx_format is not None:
        if fmt != "docx":
            raise ValueError("--format is only valid for docx exports")
        from . import docx_style
        parsed_format = docx_style.parse_format(docx_format)
    sheet = None
    # The manuscript's own format (export setting `publishing_format`)
    # stands in when the call names none; its exports keep their plain names.
    own_format = False
    if not publishing_format and fmt in ("docx", "pdf") and profile != "book":
        publishing_format = load_settings(manuscript)["publishing_format"]
        own_format = bool(publishing_format)
    if publishing_format:
        from . import publishing_format as pubfmt
        sheet = pubfmt.load(publishing_format.strip().lower())
        if (fmt == "pdf" and sheet.get("clean_copy") and profile is None
                and not notice and not watermark):
            print_ready = True
        if own_format and fmt == "pdf" and not print_ready:
            sheet = None  # a review copy keeps its own page style
    if sheet:
        if fmt not in ("docx", "pdf", "epub"):
            raise ValueError("--publishing-format is only valid for docx, "
                             "epub or pdf exports")
        if fmt == "pdf" and (profile == "book" or not print_ready):
            raise ValueError("--publishing-format with pdf needs "
                             "--print-ready (the review copy's notice page "
                             "and footer own its page style; the book "
                             "profile has its own)")
    if file:
        file = file.strip().lstrip("./")
        if not file.endswith(".md"):
            file += ".md"
        only = [file]
    if profile is not None and profile not in PDF_PROFILES:
        raise ValueError(f"unknown PDF profile '{profile}' — one of "
                         + ", ".join(PDF_PROFILES))
    if profile and fmt != "pdf":
        raise ValueError("--profile is only valid for PDF exports")
    profile = profile or ("print" if print_ready else "review")
    book = profile == "book"
    trim = (float(manuscript.get("trim_width") or 0),
            float(manuscript.get("trim_height") or 0))
    if book and not (trim[0] and trim[1]):
        raise RuntimeError(
            "the book profile needs the manuscript's trim size — set it "
            "with 'authorlm manuscript set --trim-size 6x9' (inches; "
            "KDP's standard list is in the docs)")
    bleed = bool(manuscript.get("bleed"))
    settings = load_settings(manuscript)
    variant = variant or settings["variant"] or "images"
    title = settings["title"] or manuscript["name"]
    review_copy = fmt == "pdf" and profile == "review"
    author = manuscript.get("author", "").strip()
    copyright_owner = manuscript.get("copyright_owner", "").strip()
    if review_copy and (not author or not copyright_owner):
        missing = [name for name, value in (
            ("author", author), ("copyright_owner", copyright_owner)
        ) if not value]
        raise RuntimeError(
            "review PDF needs manuscript metadata: " + ", ".join(missing)
            + " — set it with 'authorlm manuscript set'")
    root = Path(manuscript["path"])
    extra = None
    if file and file not in read_manuscript_files(root):
        one_off = one_off_text(root, file)
        extra = {file: one_off} if one_off is not None else None
    pages, order, warnings = publish_pages(
        manuscript, variant, only,
        semantic_sections=(fmt in ("pdf", "epub")), fmt=fmt, extra=extra,
        added=added,
    )
    text = joined_pages(pages)
    if not order:
        raise LookupError("the manuscript has no content files to combine")
    if file:
        title = Path(file).stem
    elif only:
        title = f"{title} - {selection_slug(order)}"
    elif added:
        title = f"{title} - with {selection_slug([p.path for p in added])}"
    if book:
        title = f"{title} - book"  # never overwrites the review copy
    if sheet and not own_format:
        title = f"{title} - {sheet['name']}"  # never overwrites the plain export
    # A copy marked for one reader is its own file (and its own Drive
    # upload): the next reader's copy never overwrites it, nor the clean one.
    recipient = watermark or notice
    if recipient:
        title = f"{title} - {recipient}"
    export_dir = root / EXPORT_DIR
    export_dir.mkdir(exist_ok=True)
    md_path = export_dir / export_filename(title)
    layout: dict = {}
    format_tex = None
    if sheet:
        book_title = settings["title"] or manuscript["name"]
        surname = settings["surname"] or (author.split()[-1] if author else "")
        short = settings["short_title"] or book_title
        contact = [c.strip() for c in settings["contact"].split("|") if c.strip()]
        words = pubfmt.rounded(pubfmt.word_count(text),
                               sheet.get("word_count_round", 1))
        if sheet.get("scene_break"):
            text, _ = pubfmt.scene_breaks(text, sheet["scene_break"], fmt)
        if sheet.get("title_page") == "shunn" and not contact and fmt != "epub":
            warnings.append("the title page has no contact details — set them "
                            "with: authorlm export set contact 'Name | Street "
                            "| City | Phone | Email'")
        if fmt == "docx":
            margin = sheet.get("margin_in")
            layout = {"margin": round(1440 * margin) if margin else None,
                      "header": (pubfmt.header_text(sheet, surname, short)
                                 if sheet.get("running_header") else None),
                      "title_page": ({"kind": sheet["title_page"],
                                      "title": book_title, "author": author,
                                      "contact": contact, "words": words}
                                     if sheet.get("title_page") else None)}
            layout.update(pubfmt.docx_page(sheet))
        elif fmt == "pdf":
            text = pubfmt.latex_title_page(sheet, book_title, author,
                                           contact, words) + text
            format_tex = md_path.with_suffix(".format.tex")
            format_tex.write_text(pubfmt.latex_header(sheet, surname, short)
                                  + "\n", encoding="utf-8")
        else:
            left = [k for k in pubfmt.EPUB_LEFT_OUT if sheet.get(k)]
            if left:
                warnings.append(f"epub is reflowable: the {sheet['name']} "
                                "format's " + ", ".join(left)
                                + " do not apply and were left out")
            format_tex = md_path.with_suffix(".format.css")
            format_tex.write_text(pubfmt.epub_css(sheet), encoding="utf-8")
        result_format = sheet["name"]
    if fmt == "epub":
        from . import epub_finish
        text, small = epub_finish.shrink_pictures(
            text, root, (settings.get("picture_paper") or "").strip())
        warnings.extend(small)
    md_path.write_text(text, encoding="utf-8")
    result = {"markdown": str(md_path), "variant": variant,
              "files": order, "warnings": warnings}
    if sheet:
        result["publishing_format"] = result_format
    if fmt == "pdf":
        result["mode"] = profile
    if fmt == "md":
        return result

    if shutil.which("pandoc") is None:
        raise RuntimeError(
            "pandoc is required for docx/epub/pdf export — "
            "brew install pandoc")
    # Review and print-ready PDFs must not share a path: exporting one
    # mode after the other would silently overwrite the other artifact
    # (watermarked file sent to print, or clean file shared as "review").
    if fmt == "pdf":
        out_path = md_path.with_name(
            md_path.stem + (".review.pdf" if review_copy else ".print.pdf"))
    else:
        out_path = md_path.with_suffix(f".{fmt}")
    pandoc_cwd = root
    if fmt in ("pdf", "epub"):
        command = [
            "pandoc", str(md_path), "-o", str(out_path),
            "--defaults", str(PUBLICATION_DIR / "common.yaml"),
            "--defaults", str(PUBLICATION_DIR
                              / ("book.yaml" if book else f"{fmt}.yaml")),
            "--resource-path", str(root),
        ]
        # Pandoc resolves paths declared inside defaults files relative to
        # its working directory. Running at the packaged profile directory
        # keeps the profiles relocatable; resource-path keeps manuscript
        # images relative to the manuscript root.
        pandoc_cwd = PUBLICATION_DIR
    else:
        command = ["pandoc", str(md_path), "-o", str(out_path),
                   "--from", "markdown+smart", "--standalone"]
    copyright_line = (f"Copyright © {date.today().year} {copyright_owner}"
                      if copyright_owner else "")
    if author:
        command += ["--metadata", f"author={author}"]
    if copyright_line and fmt in ("docx", "pdf"):
        command += ["--metadata", f"subject={copyright_line}"]
    if fmt == "docx":
        # No metadata title block: title.md leads as front matter (the
        # ratified export shape) and pandoc would render a duplicate.
        if settings["reference_docx"]:
            command += ["--reference-doc", settings["reference_docx"]]
    if fmt == "pdf":
        if settings["pdf_engine"]:
            command += ["--pdf-engine", settings["pdf_engine"]]
        main_font = (sheet or {}).get("font") or settings["pdf_font"]
        if sheet and pubfmt.office_font(sheet.get("font")):
            main_font = ""  # the format's header loads it by file
        if main_font:
            command += ["-V", f"mainfont={main_font}"]
        if sheet:
            command += pubfmt.pdf_variables(sheet)
            command += ["--include-in-header", str(format_tex)]
        if settings["pdf_mathfont"]:
            command += ["-V", f"mathfont={settings['pdf_mathfont']}"]
        if review_copy:
            command += ["--metadata", "authorlm-review-copy=true",
                        "--metadata", f"copyright-owner={copyright_owner}",
                        "--metadata", f"copyright-year={date.today().year}"]
            if notice:
                command += ["--metadata", f"authorlm-review-notice={notice}"]
            if watermark:
                command += ["--metadata",
                            f"authorlm-review-watermark={watermark}"]
        if book:
            running = _latex_escape(settings["title"] or manuscript["name"])
            command += ["-V", "header-includes=\\providecommand{"
                        f"\\AuthorLMRunningBook}}{{{running}}}"]
    if fmt == "epub":
        # The reader sees this title (the generated title page, the
        # contents, the library shelf): the book's own, or the one file's
        # heading. `title` above names the output file and carries the
        # selection, the format and the recipient.
        shown = settings["title"] or manuscript["name"]
        if file and pages:
            shown = pages[0].title or shown
        command += ["--metadata", f"title={shown}",
                    "--metadata", f"lang={settings['language'] or 'en'}"]
        if copyright_line:
            command += ["--metadata", f"rights={copyright_line}"]
        command += ["--metadata", "toc-title=Contents",
                    "--metadata", "identifier=" + epub_finish.book_identifier(
                        manuscript["name"], shown)]
        if (manuscript.get("publisher") or "").strip():
            command += ["--metadata",
                        f"publisher={manuscript['publisher'].strip()}"]
        if (settings.get("description") or "").strip():
            command += ["--metadata",
                        f"description={settings['description'].strip()}"]
        if not contents_show_subheadings(manuscript):
            # One entry per level-1 heading, on the contents page and in
            # the device's menu alike (pandoc writes both from this).
            command += ["--toc-depth=1"]
        if sheet:
            command += ["--css", str(format_tex)]
        if any(page.name == "title.md" for page in pages):
            # The book has its own title page: no second, generated one.
            command += ["--epub-title-page=false"]
        if settings["cover_image"]:
            cover = Path(settings["cover_image"])
            if not cover.is_absolute():
                cover = root / cover
            command += ["--epub-cover-image",
                        str(epub_finish.light_cover(cover, root))]
    def run_pandoc(extra: list[str], source: Path = md_path,
                   out: Path = out_path) -> None:
        proc = subprocess.run(["pandoc", str(source), "-o", str(out)]
                              + command[4:] + extra, cwd=pandoc_cwd,
                              capture_output=True, text=True)
        if proc.returncode != 0:
            raise RuntimeError(
                f"pandoc failed: {proc.stderr.strip()[:400]}")

    if not book:
        run_pandoc([])
        if fmt == "epub":
            epub_finish.link_notes_back(out_path)
            epub_finish.add_landmarks(out_path)
            epub_finish.plain_headings_as_text(out_path)
        styles = None
        if sheet:
            styles = {**pubfmt.docx_format(sheet), **(parsed_format or {})}
            if sheet.get("indent_in") is not None:
                styles["indent"] = round(1440 * sheet["indent_in"])
            if sheet.get("chapter_drop_in") is not None:
                styles["drop"] = round(1440 * sheet["chapter_drop_in"])
            for key, name in (("footnote_spacing", "footnote-spacing"),
                              ("align", "align"), ("scene_break", "scene-break"),
                              ("plain_headings", "plain-headings")):
                if sheet.get(key):
                    styles[name] = sheet[key]
        else:
            styles = parsed_format
        if fmt == "docx" and (watermark or styles or layout):
            from . import docx_style
            docx_style.apply(out_path, watermark or None, styles,
                             {k: v for k, v in layout.items() if v})
        if fmt == "docx" and doc_build is not None and not sheet:
            result["doc_pages"] = pages
        if len(result.get("doc_pages") or []) > 1:
            marked = [f"{PAGE_MARK}{i:04d}\n\n{page.text}"
                      for i, page in enumerate(pages)]
            marked.append(f"{PAGE_MARK}{len(pages):04d}")
            if watermark:
                from . import docx_style
                try:
                    docx_style.draw_watermark(watermark, doc_build / "mark.png")
                    marked.append(f"![](<{doc_build / 'mark.png'}>)")
                except ImportError:
                    warnings.append("Pillow is not installed, so the diagonal "
                                    "mark cannot name the reader: pip install "
                                    "pillow")
            source = doc_build / "pages.md"
            source.write_text("\n\n".join(marked) + "\n", encoding="utf-8")
            run_pandoc([], source, doc_build / "pages.docx")
            if styles:
                docx_style.apply(doc_build / "pages.docx", None, styles)
            result["doc_build"] = str(doc_build / "pages.docx")
        result[fmt] = str(out_path)
        return result

    # Two passes at most: the gutter depends on the page count, and the
    # page count depends (slightly) on the gutter. Build at the assumed
    # band, read the count, rebuild only if the band moved.
    pages = None
    geometry = book_geometry(trim[0], trim[1], bleed, pages)
    run_pandoc(["-V", f"geometry={geometry}"])
    pages = pdf_page_count(out_path)
    final_geometry = book_geometry(trim[0], trim[1], bleed, pages)
    if final_geometry != geometry:
        geometry = final_geometry
        run_pandoc(["-V", f"geometry={geometry}"])
        pages = pdf_page_count(out_path) or pages
    result[fmt] = str(out_path)
    result["pages"] = pages
    result["geometry"] = geometry
    result["trim"] = f"{trim[0]:g}x{trim[1]:g}" + (" +bleed" if bleed else "")
    warnings.extend(kdp_checks(manuscript, pages))
    return result
