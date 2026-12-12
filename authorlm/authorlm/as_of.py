"""The manuscript as it stood on a past day, rebuilt from version history.

Every collect, pull, settle and accept records a version: the whole set of
files, the table of contents among them (`revisions.record_version`). The
manuscript *as of* a day is the newest version recorded before that day
ended on this machine's clock. `export --as-of DAY` writes that version's
table of contents and the files it lists into a scratch folder and runs the
ordinary export on it, so the Google Doc, docx, epub or pdf of a past day
is built by the same code as today's, with today's export settings and
pictures (the text and the table of contents are the past day's; the look
is today's).

What history cannot give back (owner, asked 2026-12-11): an edit made in
the Google Doc reaches version history only when it is pulled, so a Doc
edit made before the day and pulled after it is missing from that day's
version. Google keeps the Doc's own revisions only for weeks, so they
cannot fill the gap. `AsOf.next_version_at` names when the next version
was recorded, so the reader can see how wide the gap is.

Only the files the table of contents listed then are written: a file that
existed but sat outside the book is left out. A listed file the version
does not hold is named in `AsOf.missing`. A version from before toc.toml
holds `toc.md`, a numbered list (`1. preface.md — Preface`); it is
rewritten as a flat toc.toml. A version with neither keeps its files in
their recorded order.
"""
from __future__ import annotations

import re
import shutil
import tomllib
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

from . import revisions
from .structure import TOC_FILENAME, parse_toc_tree

OLD_TOC_FILENAME = "toc.md"
_OLD_TOC_LINE = re.compile(r"^\s*\d+\.\s+(\S+\.md)\b")


@dataclass
class AsOf:
    """One past day's manuscript: the version, its toc and listed files."""
    day: date
    version_no: int
    recorded_at: str
    next_version_at: str | None
    toc_text: str
    files: dict[str, str]          # listed files, in reading order
    missing: list[str] = field(default_factory=list)


def end_of_day_utc(day: date) -> str:
    """The moment `day` ends on this machine's clock, as UTC text that
    compares with every `created_at` (ISO, `Z`)."""
    local_end = datetime.combine(day + timedelta(days=1), time()).astimezone()
    return local_end.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


def flat_toc_from_old(old_toc: str) -> str:
    """toc.toml text from an old numbered toc.md, one root chapter per
    numbered line, in its order."""
    names = [m.group(1) for line in old_toc.splitlines()
             if (m := _OLD_TOC_LINE.match(line))]
    return "".join(f'[[chapter]]\nfile = "{name}"\n\n' for name in names)


def manuscript_as_of(db, manuscript: dict, day: date) -> AsOf:
    """The version current when `day` ended. LookupError when the
    manuscript had no version yet."""
    moment = end_of_day_utc(day)
    version = revisions.version_as_of(db, manuscript["id"], moment)
    if version is None:
        raise LookupError(f"{manuscript['name']} has no version recorded "
                          f"on or before {day.isoformat()}")
    later = db.one("SELECT created_at FROM manuscript_versions "
                   "WHERE manuscript_id = ? AND created_at > ? "
                   "ORDER BY created_at LIMIT 1",
                   (manuscript["id"], moment))
    held = revisions.files_at(db, version["id"])
    names_in_order = [row["name"] for row in db.all(
        "SELECT name FROM version_files WHERE version_id = ? "
        "ORDER BY position", (version["id"],))]
    if TOC_FILENAME in held:
        toc_text = held[TOC_FILENAME]
    elif OLD_TOC_FILENAME in held:
        toc_text = flat_toc_from_old(held[OLD_TOC_FILENAME])
    else:
        toc_text = "".join(f'[[chapter]]\nfile = "{name}"\n\n'
                           for name in names_in_order
                           if name.endswith(".md"))
    listed = [name for name, _ in parse_toc_tree(toc_text)]
    return AsOf(day=day, version_no=version["version_no"],
                recorded_at=version["created_at"],
                next_version_at=later["created_at"] if later else None,
                toc_text=toc_text,
                files={name: held[name] for name in listed if name in held},
                missing=[name for name in listed if name not in held])


def _paths_in_settings(settings_text: str) -> list[str]:
    """Relative paths the export settings name (reference docx, cover)."""
    try:
        data = tomllib.loads(settings_text)
    except tomllib.TOMLDecodeError:
        return []
    return [value for value in data.values()
            if isinstance(value, str) and "/" in value
            and not value.startswith("/") and not value.startswith("http")]


def write_folder(past: AsOf, source_root: Path, folder: Path) -> None:
    """Lay the past manuscript out in `folder` as a manuscript root: its
    toc.toml and listed files, today's export settings and the files they
    name copied into `_exports/`, and every other `_` folder of the live
    manuscript linked (pictures, assets), read-only by use. `_exports/` is
    a real folder, so an export writes nothing into the live one."""
    folder.mkdir(parents=True, exist_ok=True)
    (folder / TOC_FILENAME).write_text(past.toc_text, encoding="utf-8")
    for name, text in past.files.items():
        target = folder / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    exports = folder / "_exports"
    exports.mkdir(exist_ok=True)
    settings = source_root / "_exports" / "settings.toml"
    if settings.is_file():
        text = settings.read_text(encoding="utf-8")
        (exports / "settings.toml").write_text(text, encoding="utf-8")
        for relative in _paths_in_settings(text):
            if relative.startswith("_exports/"):
                source = source_root / relative
                if source.is_file():
                    shutil.copy2(source, folder / relative)
    for entry in source_root.iterdir():
        if (entry.is_dir() and entry.name.startswith("_")
                and entry.name != "_exports"
                and not (folder / entry.name).exists()):
            (folder / entry.name).symlink_to(entry, target_is_directory=True)


def dated_name(name: str, day: date) -> str:
    """An export file's name with the day in it, so a past export never
    replaces today's file or the Doc uploaded from it."""
    path = Path(name)
    return f"{path.stem} as of {day.isoformat()}{path.suffix}"
