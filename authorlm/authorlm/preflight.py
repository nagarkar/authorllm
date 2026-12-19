"""Preflight: the checks on a book before it is published.

`authorlm export preflight` takes the same selection as every export
(`--chapters`, `--file`, `--page`, or the whole book), builds the ebook
of it, and reports one line per check. It is the one place the checks on
the book itself are written down (owner: "Where do we standardize the
checks on the book itself?"); before this each was run by hand and
remembered. Nothing here calls a model, so a run costs nothing.

A check ends in one of three states, and the report never blurs them:

- `ok`: looked, and nothing is wrong.
- `problem`: looked, and something a reader or a store would meet is
  wrong. Any problem makes the run fail (exit 1).
- `not checked`: could not look (no Doc, no epubcheck on this machine),
  with the reason. Never counted as ok.

The checks, in the order they run:

1. **Doc**: each file of the selection matches its Google Doc tab.
2. **Tags and math**: `export check`'s lint (`export.check_manuscript`).
3. **Notes**: every note mark has its note, and every note is used
   exactly once.
4. **Build**: the ebook builds, with the export's own warnings (a
   missing or small picture, an unresolved tag).
5. **Validator**: epubcheck passes the built file.
6. **Leftovers**: no editor's mark or tag reached a reader's page.
7. **Identity**: title, author, publisher, language, rights and cover.
8. **Contents**: every printed chapter heading is in the contents list.
9. **Spelling pairs**: no word is spelled two ways (toward and towards).
   Two spellings may each be meant, so this is reported as a problem to
   settle, with where each stands.

Checks that need judgment (facts, references, a proofread) are not here:
they are a reader's work, a person's or a model's, and are asked for
separately.
"""
from __future__ import annotations

import re
import shutil
import subprocess
import zipfile
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

OK, PROBLEM, NOT_CHECKED = "ok", "problem", "not checked"

# What must never reach a reader's page: editor's notes and unresolved tags.
LEFTOVERS = (
    "[Footnote:", "[Explain:", "[Omit", "[/Omit", "[Only", "[/Only",
    "[Voice:", "[Illustration:", "[Unverified", "verify against a source",
    "TODO", "TK ", "XXX", "<<", ">>", "{{", "}}", "AUTHORLMPAGE")

# Spellings that differ by convention: (one form, the other), as regexes
# over whole words. A book keeps to one of each pair.
SPELLING_PAIRS = (
    ("toward", "towards"), ("afterward", "afterwards"),
    ("forward", "forwards"), ("backward", "backwards"),
    ("upward", "upwards"), ("downward", "downwards"),
    ("among", "amongst"), ("while", "whilst"), ("amid", "amidst"),
    ("gray", "grey"), ("judgment", "judgement"),
    ("acknowledgment", "acknowledgement"), ("skeptic", "sceptic"),
    ("center", "centre"), ("theater", "theatre"), ("fulfill", "fulfil"),
    ("color", "colour"), ("honor", "honour"), ("favor", "favour"),
    ("labor", "labour"), ("neighbor", "neighbour"),
    ("behavior", "behaviour"), ("splendor", "splendour"),
    ("OK", "okay"))

_NOTE_USE = re.compile(r"\[\^([A-Za-z0-9_-]+)\](?!:)")
_NOTE_DEF = re.compile(r"(?m)^\[\^([A-Za-z0-9_-]+)\]:")
_TAGS = re.compile(r"<[^>]+>")
_WORD = re.compile(r"[A-Za-z]+(?:-[A-Za-z]+)+|[A-Za-z]+")


@dataclass
class Check:
    name: str
    state: str
    detail: list[str] = field(default_factory=list)


def check_notes(files: dict[str, str]) -> Check:
    """Every note mark has its note; every note is used exactly once."""
    found: list[str] = []
    for name, text in files.items():
        uses = Counter(_NOTE_USE.findall(text))
        defs = Counter(_NOTE_DEF.findall(text))
        for label in sorted(set(uses) - set(defs)):
            found.append(f"{name}: note mark [^{label}] has no note")
        for label in sorted(set(defs) - set(uses)):
            found.append(f"{name}: note [^{label}] is never used")
        for label, n in sorted(defs.items()):
            if n > 1:
                found.append(f"{name}: note [^{label}] is written {n} times")
        for label, n in sorted(uses.items()):
            if n > 1 and label in defs:
                found.append(f"{name}: note [^{label}] is used {n} times")
    return Check("Notes", PROBLEM if found else OK, found)


def _prose(text: str) -> str:
    """A file's running words: no tags, links' addresses, or note marks."""
    text = re.sub(r"(?m)^\[[^\]]*\]\s*$", "", text)
    text = re.sub(r"\]\([^)]*\)", "]", text)
    return _NOTE_USE.sub("", text)


def check_spelling_pairs(files: dict[str, str]) -> Check:
    """No word spelled two ways across the selection."""
    where: dict[str, Counter[str]] = {}
    for name, text in files.items():
        for word in _WORD.findall(_prose(text)):
            where.setdefault(word.lower(), Counter())[name] += 1
    found: list[str] = []

    def places(word: str) -> str:
        return ", ".join(f"{n} in {f}" for f, n in sorted(where[word].items()))

    for a, b in SPELLING_PAIRS:
        a, b = a.lower(), b.lower()
        if a in where and b in where:
            found.append(f"'{a}' ({places(a)}) and '{b}' ({places(b)})")
    # A compound written with a hyphen in one place and closed in another.
    for word in sorted(where):
        if "-" in word:
            closed = word.replace("-", "")
            if closed in where:
                found.append(f"'{word}' ({places(word)}) and '{closed}' "
                             f"({places(closed)})")
    return Check("Spelling pairs", PROBLEM if found else OK, found)


def read_epub(path: Path) -> dict:
    """What a reader's app is given: {package, nav, pages: {name: xhtml},
    names}."""
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        package = next((z.read(n).decode("utf-8") for n in names
                        if n.endswith(".opf")), "")
        nav = next((z.read(n).decode("utf-8") for n in names
                    if n.endswith("nav.xhtml")), "")
        pages = {n: z.read(n).decode("utf-8") for n in names
                 if n.endswith(".xhtml") and not n.endswith("nav.xhtml")}
    return {"package": package, "nav": nav, "pages": pages, "names": names}


def _text(xhtml: str) -> str:
    import html
    return html.unescape(_TAGS.sub("", xhtml))


def check_leftovers(book: dict) -> Check:
    found: list[str] = []
    for name, xhtml in sorted(book["pages"].items()):
        text = _text(xhtml)
        for mark in LEFTOVERS:
            at = text.find(mark)
            if at >= 0:
                around = " ".join(text[max(0, at - 30):at + 50].split())
                found.append(f"{Path(name).name}: '{mark.strip()}' in "
                             f"\"…{around}…\"")
    return Check("Leftovers", PROBLEM if found else OK, found)


def check_identity(book: dict) -> Check:
    package = book["package"]
    found: list[str] = []
    for label, tag in (("title", "dc:title"), ("author", "dc:creator"),
                       ("publisher", "dc:publisher"),
                       ("language", "dc:language"), ("rights", "dc:rights")):
        m = re.search(rf"<{tag}[^>]*>([^<]*)</{tag}>", package)
        if not m or not m.group(1).strip():
            found.append(f"the ebook has no {label}")
    if not re.search(r'properties="[^"]*cover-image', package):
        found.append("the ebook has no cover")
    return Check("Identity", PROBLEM if found else OK, found)


def check_contents(book: dict) -> Check:
    """Every printed chapter heading is in the contents list. A heading
    marked hidden still names its page there; one marked unlisted (an
    epigraph) is left out on purpose."""
    nav = " ".join(_text(book["nav"]).split())
    found: list[str] = []
    for name, xhtml in sorted(book["pages"].items()):
        for m in re.finditer(r"<h1([^>]*)>(.*?)</h1>", xhtml, re.DOTALL):
            attrs, title = m.group(1), " ".join(_text(m.group(2)).split())
            if not title or "unlisted" in attrs or "titlepage" in attrs:
                continue
            if "authorlm-heading-plain" in attrs:
                continue
            if title not in nav:
                found.append(f"'{title}' ({Path(name).name}) is not in the "
                             "contents list")
    return Check("Contents", PROBLEM if found else OK, found)


def run_epubcheck(path: Path) -> Check:
    if shutil.which("epubcheck") is None:
        return Check("Validator", NOT_CHECKED,
                     ["epubcheck is not installed (brew install epubcheck)"])
    done = subprocess.run(["epubcheck", str(path)], capture_output=True,
                          text=True)
    out = done.stdout + done.stderr
    lines = [ln.strip() for ln in out.splitlines()
             if re.match(r"\s*(ERROR|FATAL|WARNING)", ln)]
    if done.returncode != 0 or lines:
        return Check("Validator", PROBLEM,
                     lines[:20] or ["epubcheck failed: " + out.strip()[-300:]])
    return Check("Validator", OK)


def run(db, manuscript: dict, only: list[str] | None = None,
        file: str | None = None, added: list | None = None,
        doc_state: Callable[[str], str] | None = None) -> dict:
    """Run every check on a selection. `doc_state(file)` returns a file's
    state against its Doc tab ("unchanged", "doc_ahead", …) and raises
    LookupError when the file has no tab; None means the Doc cannot be
    reached. Returns {checks: [Check], files, epub, failed}."""
    from . import export as ex
    from .revisions import read_manuscript_files

    checks: list[Check] = []
    try:
        built = ex.export_published(db, manuscript, fmt="epub", only=only,
                                    file=file, added=added)
    except (RuntimeError, LookupError, ValueError) as err:
        return {"checks": [Check("Build", PROBLEM, [str(err)])], "files": [],
                "epub": "", "failed": True}
    order = built["files"]
    root = Path(manuscript["path"])
    on_disk = read_manuscript_files(root)
    files = {name: on_disk[name] for name in order if name in on_disk}

    if doc_state is None:
        checks.append(Check("Doc", NOT_CHECKED,
                            ["the Google Doc could not be reached"]))
    else:
        found, skipped = [], []
        for name in files:
            try:
                state = doc_state(name)
            except LookupError:
                skipped.append(f"{name} has no tab in the Doc")
                continue
            except Exception as err:  # noqa: BLE001 - the network's errors
                skipped.append(f"{name}: {str(err)[:120]}")
                continue
            if state != "unchanged":
                found.append(f"{name}: {state.replace('_', ' ')}")
        checks.append(Check("Doc", PROBLEM if found
                            else NOT_CHECKED if skipped else OK,
                            found + skipped))

    selected = set(order)
    lint = [p for p in ex.check_manuscript(manuscript)
            if p.split(":", 1)[0] in selected or ":" not in p]
    checks.append(Check("Tags and math", PROBLEM if lint else OK, lint))
    checks.append(check_notes(files))
    checks.append(Check("Build", PROBLEM if built["warnings"] else OK,
                        list(built["warnings"])))
    epub = Path(built["epub"])
    checks.append(run_epubcheck(epub))
    book = read_epub(epub)
    checks.append(check_leftovers(book))
    checks.append(check_identity(book))
    checks.append(check_contents(book))
    checks.append(check_spelling_pairs(files))
    return {"checks": checks, "files": order, "epub": str(epub),
            "failed": any(c.state == PROBLEM for c in checks)}
