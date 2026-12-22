"""What a sold ebook needs beyond pandoc's conversion: pictures small
enough to deliver, each with words a screen reader can say, notes that
lead back to their place, and one identity across builds.

Rules (owner):
- A picture in an ebook is a JPEG. A store charges delivery by file
  size, and a PNG plate is several times its JPEG at no visible gain.
  The manuscript's own picture files are never changed: the copies live
  under `_exports/.epub-media/`.
- A picture's description for a screen reader is its caption, or else
  the first sentence of its illustration description that says what is
  in the picture (a sentence that only gives its shape is passed over).
- A cover is a JPEG of ordinary weight too: a heavier one is re-encoded
  into the same folder of copies.
- A reader's app is told where the contents are and where the body
  begins, so it can open the book there.
- An ebook's page colour is the reader's, not the book's. A book of
  engravings on tinted paper may set `picture_paper = "white"` so its
  pictures meld into the common white page; the default leaves every
  picture's colours alone, since a colour plate has no paper to remove.
- Every note links back to its marker. Pandoc's EPUB 3 notes are
  pop-ups with no way back in a reader that does not pop them up.
- A book's identifier is the same at every build, so a store or a
  reader's library sees one book, not a new one each time.

Exports: `alt_attribute`, `shrink_pictures`, `light_cover`,
`book_identifier`, `link_notes_back`, `add_landmarks`.
"""
from __future__ import annotations

import re
import uuid
import zipfile
from pathlib import Path

MEDIA_DIR = "_exports/.epub-media"
JPEG_QUALITY = 85
ALT_LIMIT = 240
PAPER_LIFT = 270   # over 255, so the paper's grain goes to white too
TRIM_INK = 200     # a tone darker than this is drawing, not paper
TRIM_MARGIN = 0.04 # share of the longer side kept around the drawing
EDGE_FADE = 0.035  # share of the shorter side that fades out at each edge

_PICTURE = re.compile(
    r"^!\[(?P<alt>[^\]]*)\]\((?P<src>[^)\s]+\.png)\)(?P<attrs>\{[^}]*\})?[ \t]*$",
    re.I | re.M)
_NOTE = re.compile(
    r'(<aside epub:type="footnote" role="doc-footnote" id="fn(?P<n>\d+)">)'
    r"(?P<body>.*?)</aside>", re.S)

# "A tall upright picture." tells the illustrator the plate's shape and a
# listener nothing.
_SHAPE_ONLY = re.compile(
    r"^(?:an?|the)\s+(?:(?:tall|wide|upright|square|portrait|landscape|"
    r"vertical|horizontal|narrow|long|full-page|single)[\s,]+)+"
    r"(?:picture|image|illustration|plate|format|composition)\.$", re.I)
COVER_LIMIT = 1_000_000


def alt_attribute(description: str, whole: bool = False) -> str:
    """` {alt="…"}` for a picture line: the description's first sentence,
    cut at a word if it runs long; empty when there is nothing to say.
    `whole` keeps every sentence: the author wrote these words for the
    screen reader."""
    words = " ".join((description or "").split())
    if not words:
        return ""
    sentences = re.split(r"(?<=[.!?])\s", words)
    first = words if whole else next(
        (s for s in sentences if not _SHAPE_ONLY.match(s)), sentences[0])
    if not whole and len(first) > ALT_LIMIT:
        first = first[:ALT_LIMIT].rsplit(" ", 1)[0].rstrip(",;:") + "…"
    first = first.replace("\\", "").replace('"', "'")
    return f'{{alt="{first}"}}'


def paper_to_white(image):
    """The picture with its paper taken out: an engraving drawn on tinted
    paper keeps its ink and its accent colour and loses the tint, so on a
    white page it has no edge. The paper is read from the picture itself,
    as the lightest tone near each place, and divided out."""
    from PIL import ImageChops, ImageFilter, ImageMath
    small = image.resize((max(1, image.width // 8), max(1, image.height // 8)))
    paper = (small.filter(ImageFilter.MaxFilter(9))
             .filter(ImageFilter.GaussianBlur(12))
             .resize(image.size))
    bands = []
    for ink, sheet in zip(image.split(), paper.split()):
        band = ImageMath.lambda_eval(
            lambda args: args["convert"](
                args["min"](args["float"](args["ink"]) * PAPER_LIFT
                            / args["max"](args["float"](args["sheet"]), 1), 255),
                "L"),
            ink=ink, sheet=sheet)
        bands.append(band)
    from PIL import Image, ImageDraw
    white = Image.merge("RGB", bands)
    # Whatever grain is left must not draw the picture's rectangle: the
    # outermost strip fades to pure white. A plate smaller than twice
    # the fade width has no inner rectangle to keep — leave it alone.
    edge = max(8, round(min(white.size) * EDGE_FADE))
    if white.width > 2 * edge and white.height > 2 * edge:
        mask = Image.new("L", white.size, 0)
        ImageDraw.Draw(mask).rectangle(
            (edge, edge, white.width - edge - 1, white.height - edge - 1),
            fill=255)
        mask = mask.filter(ImageFilter.GaussianBlur(edge / 2.5))
        white = Image.composite(
            white, Image.new("RGB", white.size, "white"), mask)
    # Empty paper around a small drawing is now empty page: cut it away,
    # leaving a margin, so an emblem does not sit in a tall blank block.
    drawn = white.convert("L").point(lambda v: 255 if v < TRIM_INK else 0).getbbox()
    if drawn:
        pad = round(max(white.size) * TRIM_MARGIN)
        box = (max(0, drawn[0] - pad), max(0, drawn[1] - pad),
               min(white.width, drawn[2] + pad), min(white.height, drawn[3] + pad))
        white = white.crop(box)
    return white


def shrink_pictures(text: str, root: Path,
                    paper: str = "") -> tuple[str, list[str]]:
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
        target = root / MEDIA_DIR / (
            source.stem + ("-white" if paper == "white" else "") + ".jpg")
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
                    if paper == "white":
                        image = paper_to_white(image)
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

    if not _rewrite(epub, lambda name, page: _NOTE.sub(back, page)):
        return 0
    return count


_PLAIN_HEADING = re.compile(
    r'<h1(?P<attrs>[^>]*\bauthorlm-heading-plain\b[^>]*)>(?P<body>.*?)</h1>',
    re.S)


def plain_headings_as_text(epub: Path) -> bool:
    """A heading the book sets as an ordinary paragraph becomes one in the
    built file. A reader such as Kindle spreads a heading's words evenly
    over its lines whatever the stylesheet says, so a sentence left as a
    heading breaks early ("This is the end of Seven More / Sermons to the
    Dead."). Runs after the contents list is made, so that still names
    the page."""
    return _rewrite(Path(epub), lambda name, page: _PLAIN_HEADING.sub(
        lambda m: f'<p{m.group("attrs")}>{m.group("body")}</p>', page))


def _rewrite(epub: Path, change) -> bool:
    """Run `change(name, text)` over every page of the built file and
    its package file, and write the file again when one changed."""
    with zipfile.ZipFile(epub) as source:
        items = [(info, source.read(info.filename))
                 for info in source.infolist()]
    changed, any_change = [], False
    for info, data in items:
        if info.filename.endswith((".xhtml", ".opf")):
            page = data.decode("utf-8")
            new = change(info.filename, page)
            if new != page:
                data, any_change = new.encode("utf-8"), True
        changed.append((info, data))
    if not any_change:
        return False
    scratch = epub.with_suffix(".epub.tmp")
    with zipfile.ZipFile(scratch, "w") as out:
        for info, data in changed:  # mimetype stays first and stored
            method = (zipfile.ZIP_STORED if info.filename == "mimetype"
                      else zipfile.ZIP_DEFLATED)
            out.writestr(info.filename, data, compress_type=method)
    scratch.replace(epub)
    return True


def add_landmarks(epub: Path) -> bool:
    """Name the contents and the first page of the body among the built
    file's landmarks. Returns whether the body's first page was found."""
    epub = Path(epub)
    with zipfile.ZipFile(epub) as source:
        pages = sorted(n for n in source.namelist()
                       if re.search(r"/ch\d+\.xhtml$", n))
        start = next((n for n in pages if 'epub:type="bodymatter"'
                      in source.read(n).decode("utf-8")), None)
    if start is None:
        return False
    items = ('<li><a href="#toc" epub:type="toc">Contents</a></li>'
             f'<li><a href="text/{start.rsplit("/", 1)[-1]}" '
             'epub:type="bodymatter">Start of the book</a></li>')

    def add(name: str, page: str) -> str:
        if not name.endswith("nav.xhtml") or 'epub:type="bodymatter"' in page:
            return page
        at = page.find('epub:type="landmarks"')
        if at < 0:  # pandoc writes the list only for a book with a cover
            end = page.rfind("</body>")
            block = ('<nav epub:type="landmarks" id="landmarks" '
                     f'hidden="hidden"><ol>{items}</ol></nav>\n')
            return page if end < 0 else page[:end] + block + page[end:]
        end = page.find("</ol>", at)
        return page if end < 0 else page[:end] + items + page[end:]

    _rewrite(epub, add)
    place_contents(epub)
    return True


# The pages a reader meets before the contents page.
_BEFORE_CONTENTS = ("titlepage", "copyright-page", "dedication", "epigraph")


def place_contents(epub: Path) -> bool:
    """Put the contents page in the reading order: after the cover, the
    title page, the copyright page, a dedication and an epigraph, before
    everything else. The landmarks point at it, and a landmark must be a
    page of the reading order. Returns whether it was placed."""
    epub = Path(epub)
    with zipfile.ZipFile(epub) as source:
        early = {n.rsplit("/", 1)[-1] for n in source.namelist()
                 if re.search(r"/ch\d+\.xhtml$", n) and any(
                     f'epub:type="{kind}"' in source.read(n).decode("utf-8")
                     for kind in _BEFORE_CONTENTS)}

    def place(name: str, package: str) -> str:
        if not name.endswith(".opf"):
            return package
        nav = re.search(r'<item\b[^>]*\bproperties="[^"]*\bnav\b[^"]*"[^>]*>',
                        package)
        ident = nav and re.search(r'\bid="([^"]+)"', nav.group(0))
        if not ident or re.search(
                rf'<itemref\b[^>]*idref="{re.escape(ident.group(1))}"',
                package):
            return package
        files = dict(re.findall(
            r'<item\b[^>]*\bid="([^"]+)"[^>]*\bhref="([^"]+)"', package))
        files.update((i, h) for h, i in re.findall(
            r'<item\b[^>]*\bhref="([^"]+)"[^>]*\bid="([^"]+)"', package))
        at = package.find("<itemref")
        if at < 0:
            return package
        for ref in re.finditer(r'<itemref\b[^>]*idref="([^"]+)"[^>]*/>',
                               package):
            page = files.get(ref.group(1), "").rsplit("/", 1)[-1]
            if page in early or "cover" in page:
                at = ref.end()
            else:
                break
        return (package[:at] + f'\n    <itemref idref="{ident.group(1)}" />'
                + package[at:])

    return _rewrite(epub, place)


def light_cover(cover: Path, root: Path) -> Path:
    """The cover to put in the book: itself, or a lighter JPEG copy when
    it weighs more than COVER_LIMIT. The cover file is never changed."""
    cover, root = Path(cover), Path(root)
    try:
        if cover.stat().st_size <= COVER_LIMIT:
            return cover
        from PIL import Image
        target = root / MEDIA_DIR / (cover.stem + "-cover.jpg")
        if (not target.is_file()
                or target.stat().st_mtime < cover.stat().st_mtime):
            target.parent.mkdir(parents=True, exist_ok=True)
            with Image.open(cover) as image:
                image.convert("RGB").save(target, "JPEG",
                                          quality=JPEG_QUALITY, optimize=True)
        return target if target.stat().st_size < cover.stat().st_size else cover
    except (OSError, ImportError):
        return cover
