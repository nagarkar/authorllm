"""What a sold ebook needs beyond pandoc's conversion: pictures small
enough to deliver, each with words a screen reader can say, notes that
lead back to their place, and one identity across builds.

Rules (owner):
- A picture in an ebook is a JPEG. A store charges delivery by file
  size, and a PNG plate is several times its JPEG at no visible gain.
  The manuscript's own picture files are never changed: the copies live
  under `_exports/.epub-media/`.
- A picture's description for a screen reader is its caption, or else
  the first sentence of its illustration description.
- Every note links back to its marker. Pandoc's EPUB 3 notes are
  pop-ups with no way back in a reader that does not pop them up.
- A book's identifier is the same at every build, so a store or a
  reader's library sees one book, not a new one each time.

Exports: `alt_attribute`, `shrink_pictures`, `book_identifier`,
`link_notes_back`.
"""
from __future__ import annotations

import re
import uuid
import zipfile
from pathlib import Path

MEDIA_DIR = "_exports/.epub-media"
JPEG_QUALITY = 85
ALT_LIMIT = 240

_PICTURE = re.compile(
    r"^!\[(?P<alt>[^\]]*)\]\((?P<src>[^)\s]+\.png)\)(?P<attrs>\{[^}]*\})?[ \t]*$",
    re.I | re.M)
_NOTE = re.compile(
    r'(<aside epub:type="footnote" role="doc-footnote" id="fn(?P<n>\d+)">)'
    r"(?P<body>.*?)</aside>", re.S)


def alt_attribute(description: str) -> str:
    """` {alt="…"}` for a picture line: the description's first sentence,
    cut at a word if it runs long; empty when there is nothing to say."""
    words = " ".join((description or "").split())
    if not words:
        return ""
    first = re.split(r"(?<=[.!?])\s", words, maxsplit=1)[0]
    if len(first) > ALT_LIMIT:
        first = first[:ALT_LIMIT].rsplit(" ", 1)[0].rstrip(",;:") + "…"
    first = first.replace("\\", "").replace('"', "'")
    return f'{{alt="{first}"}}'


def shrink_pictures(text: str, root: Path) -> tuple[str, list[str]]:
    """The text with each PNG picture line pointed at a JPEG copy.
    Returns (text, warnings). A picture that cannot be read keeps its
    line as it was."""
    try:
        from PIL import Image
    except ImportError:
        return text, ["Pillow is not installed, so the ebook carries its "
                      "pictures full size: pip install pillow"]
    root = Path(root)
    warnings: list[str] = []

    def swap(m: re.Match) -> str:
        source = root / m.group("src")
        if not source.is_file():
            return m.group(0)
        target = root / MEDIA_DIR / (source.stem + ".jpg")
        try:
            if (not target.is_file()
                    or target.stat().st_mtime < source.stat().st_mtime):
                target.parent.mkdir(parents=True, exist_ok=True)
                with Image.open(source) as image:
                    if image.mode in ("RGBA", "LA", "P"):
                        image = image.convert("RGBA")
                        flat = Image.new("RGB", image.size, "white")
                        flat.paste(image, mask=image.split()[-1])
                        image = flat
                    else:
                        image = image.convert("RGB")
                    image.save(target, "JPEG", quality=JPEG_QUALITY,
                               optimize=True)
        except OSError as exc:
            warnings.append(f"{m.group('src')}: kept full size ({exc})")
            return m.group(0)
        return (f"![{m.group('alt')}]({MEDIA_DIR}/{target.name})"
                f"{m.group('attrs') or ''}")

    return _PICTURE.sub(swap, text), warnings


def book_identifier(manuscript_name: str, title: str) -> str:
    """One identifier per (manuscript, shown title): a part of the book
    sold under another title is another book."""
    return "urn:uuid:" + str(uuid.uuid5(
        uuid.NAMESPACE_URL, f"authorlm:{manuscript_name}:{title}"))


def link_notes_back(epub: Path) -> int:
    """Give every note in the built file a link back to its marker.
    Returns how many notes were linked."""
    epub = Path(epub)
    count = 0

    def back(m: re.Match) -> str:
        nonlocal count
        body = m.group("body")
        if "doc-backlink" in body:
            return m.group(0)
        link = (f' <a href="#fnref{m.group("n")}" role="doc-backlink" '
                'title="Back to the text">↩\ufe0e</a>')
        at = body.rfind("</p>")
        if at < 0:
            return m.group(0)
        count += 1
        return f"{m.group(1)}{body[:at]}{link}{body[at:]}</aside>"

    with zipfile.ZipFile(epub) as source:
        items = [(info, source.read(info.filename))
                 for info in source.infolist()]
    changed = []
    for info, data in items:
        if info.filename.endswith(".xhtml"):
            page = data.decode("utf-8")
            new = _NOTE.sub(back, page)
            if new != page:
                data = new.encode("utf-8")
        changed.append((info, data))
    if not count:
        return 0
    scratch = epub.with_suffix(".epub.tmp")
    with zipfile.ZipFile(scratch, "w") as out:
        for info, data in changed:  # mimetype stays first and stored
            method = (zipfile.ZIP_STORED if info.filename == "mimetype"
                      else zipfile.ZIP_DEFLATED)
            out.writestr(info.filename, data, compress_type=method)
    scratch.replace(epub)
    return count
