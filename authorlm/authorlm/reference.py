"""A manuscript's reference material, and what its chapters are generated from.

`<manuscript folder>/reference.toml` (per manuscript; absent by default,
which means no reference material and chapters written by hand). It is a
file of its own, not a table of toc.toml: a pull that follows the Doc's
tab order rewrites toc.toml from the tab tree (`gdocs.rewrite_toc_from_doc`)
and would drop it.

    # Sent to the agent that answers paragraph comments on the audiobook
    # page, labelled as reference: text to stay consistent with, never
    # text to edit.
    files = ["~/notes/course/[0-4][0-9] *.md", "~/notes/glossary.md"]
    # Optional. When `files` together are larger than one turn takes
    # ([engines] reference_whole_chars), these are still sent whole and
    # the rest are read on request.
    whole = ["~/notes/course/3[89] *.md"]

    [generated]
    from = "the lessons in ~/notes/course/"
    by = "scripts/make-chapters.py in the course repo"

Each entry of `files` and `whole` is a file, a folder (every `*.md`
directly in it) or a glob pattern. A path starts with `~` (the owner's two
Macs have different home folders) or is relative to the manuscript folder;
a path written under the home folder in full is left out and named in
`problems`, as is an entry that matches nothing.

**What a turn gets** (`plan`). Every file whole when together they fit
`[engines] reference_whole_chars` (authorlm/config.toml, global; default
`WHOLE_CHARS`). Otherwise: the file the chapter comes from (the one whose
name, lower-cased and hyphenated, is the chapter file's name) and the
`whole` files, whole; every other file by name and size, read on request
(`reference_text` in engines/catalogue.py). A file is sent whole or not at
all: nothing is cut short.

Terms:
- **reference material**: files outside the manuscript the agent answers
  consistently with; never proposed for edit.
- **generated manuscript**: one whose chapters a script writes from
  another source, so a lasting change belongs in that source.
"""

from __future__ import annotations

import glob as globlib
import os
import re
import tomllib
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

FILENAME = "reference.toml"
WHOLE_CHARS = 400_000
WHOLE_KEY = "reference_whole_chars"
_GLOB = re.compile(r"[*?\[]")


@dataclass(frozen=True)
class RefFile:
    name: str      # what the agent calls it: the file name, unique in the set
    path: Path
    chars: int

    def text(self) -> str:
        return self.path.read_text(encoding="utf-8")


@dataclass
class Reference:
    files: list[RefFile] = field(default_factory=list)
    whole: set[str] = field(default_factory=set)   # names of the `whole` files
    generated: dict | None = None                  # {"from", "by"}
    problems: list[str] = field(default_factory=list)

    @property
    def chars(self) -> int:
        return sum(f.chars for f in self.files)

    def by_name(self, name: str) -> RefFile | None:
        return next((f for f in self.files if f.name == name), None)


def whole_chars(config: dict | None = None) -> int:
    """The most reference text one turn carries whole: `[engines]
    reference_whole_chars` in authorlm/config.toml (global), default
    WHOLE_CHARS (about 100,000 tokens: half of a 200,000-token window,
    which leaves room for the chapter, the thread and the reply)."""
    if config is None:
        from .engines import _config

        config = _config()
    raw = (config.get("engines") or {}).get(WHOLE_KEY)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return WHOLE_CHARS
    return value if value > 0 else WHOLE_CHARS


def _expand(entry: str, root: Path, problems: list[str]) -> list[Path]:
    home = str(Path.home())
    if entry == home or entry.startswith(home + os.sep):
        problems.append(f"{entry}: write the home folder as ~ (the path must "
                        "work on both Macs); left out")
        return []
    text = os.path.expanduser(entry)
    if not os.path.isabs(text):
        text = str(root / text)
    if _GLOB.search(text):
        found = [Path(p) for p in sorted(globlib.glob(text))]
    elif os.path.isdir(text):
        found = sorted(Path(text).glob("*.md"))
    else:
        found = [Path(text)]
    found = [p for p in found if p.is_file()]
    if not found:
        problems.append(f"{entry}: no such file; left out")
    return found


def load(manuscript: dict) -> Reference:
    """The manuscript's reference.toml, read now. A file that is missing
    is an empty Reference; one that does not parse is an empty Reference
    with the reason in `problems`."""
    root = Path(manuscript["path"])
    path = root / FILENAME
    out = Reference()
    if not path.exists():
        return out
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as err:
        out.problems.append(f"{FILENAME} could not be read: {err}")
        return out

    def entries(key: str) -> list[str]:
        raw = data.get(key) or []
        if isinstance(raw, str):
            raw = [raw]
        bad = [e for e in raw if not isinstance(e, str) or not e.strip()]
        if bad:
            out.problems.append(f"{key}: each entry is a path; left out {bad!r}")
        return [e.strip() for e in raw if isinstance(e, str) and e.strip()]

    seen: dict[Path, RefFile] = {}
    names: set[str] = set()

    def add(p: Path) -> RefFile | None:
        p = p.resolve()
        if p in seen:
            return seen[p]
        try:
            chars = len(p.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError) as err:
            out.problems.append(f"{p.name}: could not be read ({err}); left out")
            return None
        name = p.name if p.name not in names else f"{p.parent.name}/{p.name}"
        names.add(name)
        seen[p] = RefFile(name, p, chars)
        return seen[p]

    for entry in entries("files"):
        for p in _expand(entry, root, out.problems):
            add(p)
    for entry in entries("whole"):
        for p in _expand(entry, root, out.problems):
            f = add(p)
            if f:
                out.whole.add(f.name)
    out.files = list(seen.values())
    gen = data.get("generated")
    if isinstance(gen, dict) and (gen.get("from") or gen.get("by")):
        out.generated = {"from": str(gen.get("from") or "").strip(),
                         "by": str(gen.get("by") or "").strip()}
    return out


def slug(name: str) -> str:
    """A file name as a chapter file spells it: no extension, no accents,
    lower case, hyphens for everything else."""
    stem = name[:-3] if name.lower().endswith(".md") else name
    plain = unicodedata.normalize("NFKD", stem).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", plain.lower()).strip("-")


def source_of(ref: Reference, chapter_file: str) -> RefFile | None:
    """The reference file a chapter comes from: the one whose name spells
    the chapter file's (`slug`)."""
    want = slug(Path(chapter_file).name)
    return next((f for f in ref.files if slug(f.path.name) == want), None)


def plan(ref: Reference, chapter_file: str, limit: int | None = None) -> dict:
    """What one turn on `chapter_file` carries: `{"whole": [RefFile],
    "on_request": [RefFile], "all": bool, "limit", "chars", "source":
    RefFile | None}` (module docstring)."""
    limit = whole_chars() if limit is None else limit
    source = source_of(ref, chapter_file)
    if ref.chars <= limit:
        return {"whole": list(ref.files), "on_request": [], "all": True,
                "limit": limit, "chars": ref.chars, "source": source}
    whole: list[RefFile] = []
    spent = 0
    first = [source] if source else []
    for f in first + [f for f in ref.files if f.name in ref.whole and f is not source]:
        if spent + f.chars <= limit:
            whole.append(f)
            spent += f.chars
    keep = {f.name for f in whole}
    return {"whole": [f for f in ref.files if f.name in keep],
            "on_request": [f for f in ref.files if f.name not in keep],
            "all": False, "limit": limit, "chars": ref.chars, "source": source}


def describe(manuscript: dict) -> dict:
    """The setting as the page and `doctor` show it."""
    ref = load(manuscript)
    return {"file": str(Path(manuscript["path"]) / FILENAME),
            "files": len(ref.files), "chars": ref.chars,
            "generated": ref.generated, "problems": list(ref.problems)}
