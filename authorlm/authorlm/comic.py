"""Comic strips: a series is a manuscript, a strip is one file (one Doc tab).

A comic series is an ordinary manuscript. Its mechanical settings live in
`series.toml` at the manuscript root (`load_series`); its look and tone are
style laws the author ratified (aspects `illustration`, `tone`,
`structure`); its characters are cast slots in `illustration_cast.md`
(`| cast-id:`), rendered and picked through `illus`, like any book's cast.

**A strip file** is the record of the whole strip:

    # **#1 · Christ Is Risen**

    [Omit: all]
    ## Exchange
    topic: …
    speakers:
    - A: role of the first side
    A: line …
    [/Omit]

    [Omit: all]
    ## Take 1
    casting: A = mullah; B = herdsman
    ending: what the last panel lands on
    post: the draft post text
    Panel: what we see | cast: herdsman, padre
    PADRE: May God soften your heart, my friend.
    …
    [/Omit]

    [Omit: all]
    ## Review
    The independent reviewer's verdict on the takes (or the strip), its
    findings and its recommendation; each rewrite it proposes is added as
    a take named "Take N · review: …".
    [/Omit]

    [Omit: all]
    ## Post
    The post text that goes with the strip.
    [/Omit]

    [Strip: Christ Is Risen | number: 1]
    [Illustration: what we see in panel 1 | cast: herdsman, padre]
    ![](_illustrations/…png)
    PADRE: May God soften your heart, my friend.
    HERDSMAN (shout): …
    caption: Later that day.
    sfx: SIGH
    [/Strip]

A panel IS an `[Illustration:]` slot, so rendering, picking, the cast
plates, the off-model pin and the Doc round trip (embed lines stripped on
push, restored on pull) are `illus`'s, unchanged. Takes write their panels
as `Panel:` lines, which are not slots, so an unpicked take never renders.

**Lines.** Inside a `[Strip]` block, after a panel's tag: `NAME: text`
(speech), `NAME (thought|shout|whisper): text`, `caption: text`,
`sfx: text`. A line's identity is its panel key and its place among that
panel's lines (`n`, from 0).

**Layout** (balloon and sound-effect boxes, tails) is a JSON file beside
the pictures, `_illustrations/<stem>.comic.json`, written only by the strip
editor: positions are fractions of the panel, so a re-rendered picture
keeps its balloons. It never enters the Doc. (owner) Decided 2026-12-19:
the strip's tab is the record and no new folder or data structure is added
unless needed; the layout rides with the art in `_illustrations/`, which
already exists, because the Doc cannot carry it.

**Words are lettered by the tool, never by the image model** (owner,
2026-12-19: image models render word-free art, the tool overlays the
balloons), so rewording a line never needs a new render.

**Hidden panels** stay in the strip and in the editor (shown dimmed) but are
left out of everything that leaves it: the export, the alt text, the
published pages, the checks and what a reviewer reads. Which panels are
hidden is the editor's, like the layout, so it is kept in the layout file
(`hidden`: panel keys) and travels with the panel when panels move.

Never imports: gdocs, audiobook (the page reaches this module through
`comic_page`).

Terms:
- **strip**: one comic, one `.md` file, one Doc tab.
- **take**: one drafted casting and script, in its own `[Omit: all]` block
  until the author picks it.
- **review**: an independent reading of the takes or the strip by a model
  turn with a fresh context and no stake in the draft (`comic_page.review`);
  it runs after every draft, and on the picked strip when asked.
- **panel key**: the panel slot's key (`illus.slot_key`).
"""

from __future__ import annotations

import functools
import json
import re
import threading
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from . import illus

SERIES_FILE = "series.toml"
CAST_FILE = "illustration_cast.md"
LAYOUT_SUFFIX = ".comic.json"

DEFAULT_SERIES: dict = {
    "series": {"title": "", "slug": "", "owner_speaker": ""},
    "format": {"panels": 4, "min_panels": 3, "max_panels": 5,
               "panel_shape": "square", "colour": "black-and-white",
               "max_words_per_panel": 35},
    "lettering": {"dialogue_font": "Shantell Sans", "dialogue_weight": 700,
                  "sfx_font": "Bangers", "uppercase": True},
    "branding": {"signature": "", "site": "", "title_bar": True},
    "export": {"panel_px": 1080, "gutter_px": 24, "community_px": 1080},
    "names": {},
    "publish": {"site_repo": "", "site_slug": "", "base": "main"},
    "engine": {"name": "", "model": ""},
}

KINDS = ("speech", "thought", "shout", "whisper", "caption", "sfx")

_STRIP_OPEN = re.compile(r"^\[Strip:\s*(?P<body>[^\]]*)\]\s*$", re.I)
_STRIP_CLOSE = re.compile(r"^\[/Strip\]\s*$", re.I)
_OMIT_OPEN = re.compile(r"^\[Omit:\s*all\s*\]\s*$", re.I)
_OMIT_CLOSE = re.compile(r"^\[/Omit\]\s*$", re.I)
_HEADING = re.compile(r"^##\s+(?P<name>.+?)\s*$")
_LINE = re.compile(
    r"^(?P<who>[A-Za-z][\w .'’-]{0,40}?)\s*(?:\((?P<kind>thought|shout|whisper)\))?\s*:\s+(?P<text>\S.*)$")
_PANEL_LINE = re.compile(r"^Panel:\s*(?P<body>.+)$", re.I)
_TITLE = re.compile(r"^#\s+(?P<t>.+)$")


# ----------------------------------------------------------------- series

def load_series(root) -> dict:
    """series.toml over DEFAULT_SERIES (section by section)."""
    path = Path(root) / SERIES_FILE
    data = tomllib.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    out = {k: (dict(v) if isinstance(v, dict) else v) for k, v in DEFAULT_SERIES.items()}
    for key, value in data.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = {**out[key], **value}
        else:
            out[key] = value
    return out


def set_sources(root, chosen: dict[str, list[str]]) -> None:
    """Write the `[sources]` table of series.toml (manuscript name = the tab
    files whose writing the series draws on), leaving the rest of the file,
    its comments included, as it is."""
    path = Path(root) / SERIES_FILE
    rows = path.read_text(encoding="utf-8").split("\n") if path.exists() else []
    start = next((i for i, r in enumerate(rows) if r.strip() == "[sources]"), None)
    if start is not None:
        # The table's own entries only: a comment or blank line after them,
        # and whatever follows, stays where the author put it.
        end = start + 1
        while (end < len(rows) and rows[end].strip() and not rows[end].lstrip().startswith(("#", "["))):
            end += 1
        del rows[start:end]
    else:
        while rows and not rows[-1].strip():
            rows.pop()
        start = len(rows) + 1
        rows.append("")
    block = ["[sources]"] + [f"{json.dumps(k, ensure_ascii=False)} = "
                             f"{json.dumps(v, ensure_ascii=False)}" for k, v in chosen.items()]
    rows[start:start] = block if chosen else []
    text = "\n".join(rows).rstrip("\n") + "\n"
    tomllib.loads(text)                     # never write a file that does not parse
    path.write_text(text, encoding="utf-8")


def is_series(root) -> bool:
    return (Path(root) / SERIES_FILE).exists()


def cast_ids(root) -> list[str]:
    index, _ = illus.cast_index(Path(root))
    return sorted(index)


def speaker_cast(series: dict, speaker: str) -> str:
    """The cast id a speaker name stands for: `[names]` in series.toml, else
    the name itself lowercased with spaces as hyphens."""
    names = {k.lower(): v for k, v in (series.get("names") or {}).items()}
    key = speaker.strip().lower()
    return str(names.get(key) or key.replace(" ", "-"))


# ----------------------------------------------------------------- parsing

@dataclass
class Line:
    n: int
    kind: str
    speaker: str
    text: str
    lineno: int  # 1-based, in the file

    def as_dict(self) -> dict:
        return {"n": self.n, "kind": self.kind, "speaker": self.speaker,
                "text": self.text, "lineno": self.lineno}


@dataclass
class Panel:
    index: int
    tag_line: int
    slot: dict
    embed: str | None
    lines: list[Line] = field(default_factory=list)

    @property
    def key(self) -> str | None:
        return illus.slot_key(self.slot)


def parse_line(text: str) -> tuple[str, str, str] | None:
    """(kind, speaker, text) for one strip line, or None."""
    s = text.strip()
    if not s:
        return None
    low = s.lower()
    for kind in ("caption", "sfx"):
        if low.startswith(kind + ":"):
            return kind, "", s[len(kind) + 1:].strip()
    m = _LINE.match(s)
    if not m:
        return None
    return (m.group("kind") or "speech").lower(), m.group("who").strip(), m.group("text").strip()


def _strip_options(body: str) -> tuple[str, dict]:
    parts = [p.strip() for p in body.split("|")]
    opts = {}
    for p in parts[1:]:
        if ":" in p:
            k, v = p.split(":", 1)
            opts[k.strip().lower()] = v.strip()
    return parts[0], opts


def parse_strip(text: str, prompts: dict[str, str] | None = None) -> dict:
    """A strip file as data: title, exchange, takes, post, strip block."""
    lines = text.split("\n")
    title = ""
    for ln in lines:
        m = _TITLE.match(ln)
        if m:
            title = m.group("t").replace("**", "").strip()
            break
    blocks: list[dict] = []          # the [Omit: all] blocks with a ## heading
    strip = None
    panels: list[Panel] = []
    i = 0
    while i < len(lines):
        ln = lines[i]
        if _OMIT_OPEN.match(ln):
            j = i + 1
            while j < len(lines) and not _OMIT_CLOSE.match(lines[j]):
                j += 1
            body = lines[i + 1:j]
            name = ""
            if body and _HEADING.match(body[0].strip()):
                name = _HEADING.match(body[0].strip()).group("name").strip()
                body = body[1:]
            blocks.append({"name": name, "start": i + 1, "end": j + 1,
                           "body": "\n".join(body).strip("\n")})
            i = j + 1
            continue
        sm = _STRIP_OPEN.match(ln)
        if sm:
            name, opts = _strip_options(sm.group("body"))
            strip = {"title": name, "number": opts.get("number", ""),
                     "start": i + 1, "end": None}
            current: Panel | None = None
            j = i + 1
            while j < len(lines) and not _STRIP_CLOSE.match(lines[j]):
                row = lines[j]
                tag = illus.parse_tag(row)
                if tag:
                    slot = {**tag, "line": j + 1}
                    if tag.get("ref") and prompts and tag["ref"] in prompts:
                        slot["prompt"] = " ".join(prompts[tag["ref"]].split())
                    slot["key"] = illus.slot_key(slot)
                    current = Panel(len(panels), j + 1, slot, None)
                    panels.append(current)
                elif current is not None and row.startswith("![") and current.embed is None:
                    current.embed = row.strip()[row.find("(") + 1:].rstrip(") \t")
                elif current is not None:
                    parsed = parse_line(row)
                    if parsed:
                        kind, who, said = parsed
                        current.lines.append(Line(len(current.lines), kind, who, said, j + 1))
                j += 1
            strip["end"] = j + 1
            i = j + 1
            continue
        i += 1
    exchange = next((b for b in blocks if b["name"].lower() == "exchange"), None)
    post = next((b for b in blocks if b["name"].lower() == "post"), None)
    takes = [b for b in blocks if b["name"].lower().startswith("take")]
    review = next((b for b in blocks if b["name"].lower() == "review"), None)
    return {"title": title, "exchange": exchange, "post": post, "review": review,
            "takes": [{**t, **parse_take(t["body"])} for t in takes],
            "strip": strip, "panels": panels}


def parse_take(body: str) -> dict:
    """A take's casting, ending, post and panels (`Panel:` lines)."""
    out = {"casting": "", "ending": "", "postText": "", "note": "", "summary": "",
           "inUse": False, "panels": []}
    current = None
    for row in body.split("\n"):
        s = row.strip()
        low = s.lower()
        if low.startswith("casting:"):
            out["casting"] = s[8:].strip()
        elif low.startswith("ending:"):
            out["ending"] = s[7:].strip()
        elif low.startswith("post:"):
            out["postText"] = s[5:].strip()
        elif low.startswith("note:") and current is None:
            out["note"] = s[5:].strip()
        elif low.startswith("summary:") and current is None:
            out["summary"] = s[8:].strip()
        elif low.startswith("status:") and current is None:
            out["inUse"] = s[7:].strip().lower() == IN_USE
        elif _PANEL_LINE.match(s):
            desc, opts = _strip_options(_PANEL_LINE.match(s).group("body"))
            cast = [c.strip().lower() for c in opts.get("cast", "").split(",") if c.strip()]
            current = {"description": desc, "cast": cast, "lines": []}
            out["panels"].append(current)
        elif current is not None:
            parsed = parse_line(s)
            if parsed:
                kind, who, said = parsed
                current["lines"].append({"kind": kind, "speaker": who, "text": said})
    return out


# ----------------------------------------------------------------- writing

BREAK = " / "


def plain(text: str) -> str:
    """A line's words with its lettering marks taken out: `*italic*`,
    `**bold**` (`***both***`), the line break ` / ` and the join ` // `
    (one speaker's two beats in two joined ovals). What is read aloud,
    counted, or written as alt text is the plain words, so emphasis or a
    break never changes a voice. A mark with no partner stays as written."""
    parts = re.split(r"(\*\*|\*)", str(text))
    keep = {m: parts.count(m) - parts.count(m) % 2 for m in ("**", "*")}
    out = []
    for part in parts:
        if part in keep and keep[part] > 0:
            keep[part] -= 1
            continue
        out.append(part)
    words = re.sub(r"\s/\s", " ", re.sub(r"\s*//\s*", " ", "".join(out)))
    return " ".join(words.split())


def format_line(kind: str, speaker: str, text: str) -> str:
    # A balloon is one row of the script, so a typed line break is kept as
    # ` / ` (the lettering breaks the balloon's line there).
    text = BREAK.join(" ".join(r.split()) for r in str(text).split("\n") if r.strip())
    if not text:
        # `NAME: ` with nothing after it is not a line to the parser: the
        # row would stay in the file and drop out of the strip.
        raise ValueError("a line needs words; delete the line instead")
    if kind in ("caption", "sfx"):
        return f"{kind}: {text}"
    who = speaker.strip().upper() or "?"
    return f"{who}: {text}" if kind == "speech" else f"{who} ({kind}): {text}"


def _write(path: Path, lines: list[str]) -> None:
    path.write_text("\n".join(lines), encoding="utf-8")


def set_line(path: Path, panel_index: int, n: int, *, text: str | None = None,
             kind: str | None = None, speaker: str | None = None,
             prompts: dict | None = None) -> dict:
    """Rewrite one line of a panel in place (the editor's inline edit)."""
    raw = path.read_text(encoding="utf-8")
    panel = _panel(parse_strip(raw, prompts), panel_index)
    line = _line(panel, n)
    new = format_line(kind or line.kind, line.speaker if speaker is None else speaker,
                      line.text if text is None else text)
    rows = raw.split("\n")
    rows[line.lineno - 1] = new
    _write(path, rows)
    return {"line": new}


def add_line(path: Path, panel_index: int, kind: str, speaker: str, text: str,
             prompts: dict | None = None, at: int | None = None) -> dict:
    """Add a line to a panel: before line `at` (0-based) when given, else
    after its last line (or its tag and embed)."""
    if kind not in KINDS:
        raise ValueError(f"kind is one of {', '.join(KINDS)}")
    new = format_line(kind, speaker, text)
    raw = path.read_text(encoding="utf-8")
    panel = _panel(parse_strip(raw, prompts), panel_index)
    rows = raw.split("\n")
    if at is not None and 0 <= at < len(panel.lines):
        rows.insert(panel.lines[at].lineno - 1, new)
        n = at
    else:
        after = panel.lines[-1].lineno if panel.lines else panel.tag_line + (1 if panel.embed else 0)
        rows.insert(after, new)
        n = len(panel.lines)
    _write(path, rows)
    return {"n": n}


def move_line(path: Path, panel_index: int, n: int, to: int,
              prompts: dict | None = None) -> list[int]:
    """Move line `n` of a panel to place `to` (0-based): the order its
    balloons are spoken in, and the order the Short shows them. Returns
    `order`, the old line number now at each place, for move_layout_line."""
    raw = path.read_text(encoding="utf-8")
    panel = _panel(parse_strip(raw, prompts), panel_index)
    _line(panel, n)
    if not 0 <= to < len(panel.lines):
        raise ValueError(f"panel {panel.index + 1} has lines 1 to {len(panel.lines)}")
    order = list(range(len(panel.lines)))
    order.insert(to, order.pop(n))
    rows = raw.split("\n")
    texts = [rows[ln.lineno - 1] for ln in panel.lines]
    # The lines keep their rows (anything between them stays put); only
    # which line sits in each row changes.
    for slot, old in enumerate(order):
        rows[panel.lines[slot].lineno - 1] = texts[old]
    _write(path, rows)
    return order


def _panel(data: dict, index: int):
    if not 0 <= index < len(data["panels"]):
        raise ValueError(f"the strip has panels 1 to {len(data['panels'])}")
    return data["panels"][index]


def _line(panel, n: int):
    if not 0 <= n < len(panel.lines):
        raise ValueError(f"panel {panel.index + 1} has lines 1 to {len(panel.lines)}")
    return panel.lines[n]


def delete_line(path: Path, panel_index: int, n: int, prompts: dict | None = None) -> dict:
    raw = path.read_text(encoding="utf-8")
    line = _line(_panel(parse_strip(raw, prompts), panel_index), n)
    rows = raw.split("\n")
    del rows[line.lineno - 1]
    _write(path, rows)
    return {"deleted": line.as_dict()}


def _panel_blocks(path: Path) -> tuple[list[str], int, list[list[str]], int]:
    """The strip block cut into panels: (all rows, index of the first panel
    tag, each panel's rows (its tag, picture embed and lines, trailing
    blank rows dropped), index of the `[/Strip]` row)."""
    rows = path.read_text(encoding="utf-8").split("\n")
    data = parse_strip("\n".join(rows))
    if not data["strip"] or not data["panels"]:
        raise ValueError("the strip has no panels yet")
    close = data["strip"]["end"] - 1
    starts = [p.tag_line - 1 for p in data["panels"]] + [close]
    blocks = []
    for a, b in zip(starts, starts[1:]):
        block = rows[a:b]
        while block and not block[-1].strip():
            block.pop()
        blocks.append(block)
    return rows, starts[0], blocks, close


def _write_blocks(path: Path, rows: list[str], first: int, close: int,
                  blocks: list[list[str]]) -> None:
    body: list[str] = []
    for i, block in enumerate(blocks):
        body += ([""] if i else []) + block
    _write(path, rows[:first] + body + [""] + rows[close:])


def reorder_panels(path: Path, order: list[int]) -> None:
    """Put the panels in `order` (old indices, each once; every panel must
    be named). A panel's art, balloons and key go with it: they are keyed
    by the panel's name, not its place."""
    rows, first, blocks, close = _panel_blocks(path)
    if sorted(order) != list(range(len(blocks))):
        raise ValueError(f"name each of the {len(blocks)} panels once")
    _write_blocks(path, rows, first, close, [blocks[i] for i in order])


def delete_panel(path: Path, index: int) -> list[str]:
    """Take panel `index` out of the strip; returns its rows, which
    `insert_panel` puts back (undo). Its art and layout stay on disk."""
    rows, first, blocks, close = _panel_blocks(path)
    if not 0 <= index < len(blocks):
        raise ValueError(f"the strip has panels 1 to {len(blocks)}")
    if len(blocks) == 1:
        raise ValueError("a strip keeps at least one panel")
    gone = blocks.pop(index)
    _write_blocks(path, rows, first, close, blocks)
    return gone


def insert_panel(path: Path, at: int, block: list[str]) -> None:
    """Put a panel's rows back as panel `at` (the undo of delete_panel)."""
    block = [str(r) for r in block]
    if not block or not illus.parse_tag(block[0]):
        raise ValueError("a panel starts with its [Illustration:] tag")
    rows, first, blocks, close = _panel_blocks(path)
    if not 0 <= at <= len(blocks):
        raise ValueError(f"a panel goes at 1 to {len(blocks) + 1}")
    blocks.insert(at, block)
    _write_blocks(path, rows, first, close, blocks)


def set_panel_description(path: Path, panel_index: int, description: str,
                          root: Path, prompts: dict | None = None) -> dict:
    """Change what a panel shows. An externalized panel's description lives
    in its prompt file; an inline one in its tag."""
    if not description.strip():
        raise ValueError("a panel needs a description")
    raw = path.read_text(encoding="utf-8")
    panel = _panel(parse_strip(raw, prompts), panel_index)
    ref = panel.slot.get("ref")
    if ref:
        pfile = root / illus.ILLUS_DIR / illus.PROMPTS_SUBDIR / ref
        body, embeds = illus.split_prompt_embeds(pfile.read_text(encoding="utf-8"))
        pfile.write_text(illus.join_prompt_embeds(description.strip() + "\n", embeds),
                         encoding="utf-8")
    else:
        rows = raw.split("\n")
        # Only the description changes: cast, size, caption, alt and the
        # rest of the tag's options stay as they are.
        tag = rows[panel.tag_line - 1]
        desc = " ".join(description.replace("[", "(").replace("]", ")").split())
        m = re.match(r"(\s*\[Illustration:\s*)(.*?)(\s*(?:\|.*)?\]\s*)$", tag)
        rows[panel.tag_line - 1] = (m.group(1) + desc + m.group(3)) if m else \
            panel_tag(description, panel.slot.get("cast") or [])
        _write(path, rows)
    return {"description": description.strip()}


def panel_tag(description: str, cast: list[str]) -> str:
    desc = " ".join(description.replace("[", "(").replace("]", ")").split())
    return f"[Illustration: {desc}" + (f" | cast: {', '.join(cast)}" if cast else "") + "]"


def strip_block(title: str, number: str | int, panels: list[dict]) -> list[str]:
    out = [f"[Strip: {title}" + (f" | number: {number}" if str(number) else "") + "]"]
    for p in panels:
        out.append(panel_tag(p["description"], p.get("cast") or []))
        for ln in p.get("lines") or []:
            out.append(format_line(ln.get("kind", "speech"), ln.get("speaker", ""), ln["text"]))
    out.append("[/Strip]")
    return out


def omit_block(name: str, body: str) -> list[str]:
    return ["[Omit: all]", f"## {name}", *body.strip("\n").split("\n"), "[/Omit]"]


# A take's `status:` line once it is the strip (pick_take); the others have none.
IN_USE = "in use"


def take_body(take: dict) -> str:
    rows = [f"summary: {' '.join(str(take['summary']).split())}"] if take.get("summary") else []
    rows += [f"casting: {take.get('casting', '')}", f"ending: {take.get('ending', '')}",
            f"post: {' '.join(str(take.get('postText', '')).split())}"]
    if take.get("note"):
        rows.append(f"note: {' '.join(str(take['note']).split())}")
    for p in take.get("panels") or []:
        cast = p.get("cast") or []
        rows.append(f"Panel: {' '.join(p['description'].split())}"
                    + (f" | cast: {', '.join(cast)}" if cast else ""))
        for ln in p.get("lines") or []:
            rows.append(format_line(ln.get("kind", "speech"), ln.get("speaker", ""), ln["text"]))
    return "\n".join(rows)


def new_strip_text(title: str, number: int | str, exchange: str) -> str:
    return "\n".join([f"# **#{number} · {title}**", "",
                      *omit_block("Exchange", exchange), ""]) + "\n"


def write_takes(path: Path, takes: list[dict]) -> None:
    """Replace the file's takes with these (each its own Omit block), after
    the exchange."""
    raw = path.read_text(encoding="utf-8")
    data = parse_strip(raw)
    rows = raw.split("\n")
    old = data["takes"] + ([data["review"]] if data["review"] else [])
    for t in sorted(old, key=lambda b: -b["start"]):
        del rows[t["start"] - 1:t["end"]]
        if t["start"] - 1 < len(rows) and rows[t["start"] - 1] == "":
            del rows[t["start"] - 1]
    data = parse_strip("\n".join(rows))
    at = data["exchange"]["end"] if data["exchange"] else len(rows)
    block: list[str] = []
    for i, t in enumerate(takes, start=1):
        block += ["", *omit_block(f"Take {i}", take_body(t))]
    rows[at:at] = block
    _write(path, rows)


def drop_takes(path: Path, which) -> int:
    """Delete the takes `which(take)` selects (an earlier review's rewrites)."""
    raw = path.read_text(encoding="utf-8")
    gone = [t for t in parse_strip(raw)["takes"] if which(t)]
    rows = raw.split("\n")
    for t in sorted(gone, key=lambda b: -b["start"]):
        del rows[t["start"] - 1:t["end"]]
        i = t["start"] - 1
        while 0 < i < len(rows) and rows[i - 1] == "" and rows[i] == "":
            del rows[i]
    if gone:
        _write(path, rows)
    return len(gone)


def append_takes(path: Path, takes: list[dict], label: str) -> list[str]:
    """Add takes after the existing ones (a reviewer's rewrites), each
    named "Take N · <label>: <its name>". Returns the new names."""
    raw = path.read_text(encoding="utf-8")
    data = parse_strip(raw)
    rows = raw.split("\n")
    at = (data["takes"][-1]["end"] if data["takes"]
          else data["exchange"]["end"] if data["exchange"] else len(rows))
    names, block = [], []
    for i, t in enumerate(takes, start=len(data["takes"]) + 1):
        name = f"Take {i} · {label}: {' '.join(str(t.get('title') or '').split())}".rstrip(": ")
        names.append(name)
        block += ["", *omit_block(name, take_body(t))]
    rows[at:at] = block
    _write(path, rows)
    return names


def set_review(path: Path, text: str) -> None:
    """Write (or replace) the `## Review` block: after the takes when there
    are any, else after the exchange, before the post and the strip."""
    raw = path.read_text(encoding="utf-8")
    data = parse_strip(raw)
    rows = raw.split("\n")
    if data["review"]:
        r = data["review"]
        rows[r["start"] - 1:r["end"]] = omit_block("Review", text)
    else:
        at = (data["takes"][-1]["end"] if data["takes"]
              else data["exchange"]["end"] if data["exchange"] else 0)
        rows[at:at] = ["", *omit_block("Review", text)]
    _write(path, rows)


def shown(data: dict) -> list:
    """The panels that go out: every panel whose key is not hidden
    (`data["hidden"]`, filled in by whoever loaded the strip)."""
    hidden = data.get("hidden") or ()
    return [p for p in data["panels"] if getattr(p, "key", None) not in hidden or not hidden]


def strip_script(data: dict) -> str:
    """The picked strip as a script a reader (or a reviewer) can follow:
    each shown panel's description and cast, then its lines."""
    rows = []
    for p in shown(data):
        cast = p.slot.get("cast") or []
        rows.append(f"Panel {p.index + 1}: {' '.join(str(p.slot.get('prompt', '')).split())}"
                    + (f" | cast: {', '.join(cast)}" if cast else ""))
        rows += [format_line(ln.kind, ln.speaker, ln.text) for ln in p.lines]
    return "\n".join(rows)


def pick_take(path: Path, number: int) -> dict:
    """Make take `number` (1-based) the strip: it becomes the `[Strip]`
    block and the `## Post` block, replacing any strip already there. The
    takes and the review stay, so the takes say which one is in use: the
    picked take gets `status: in use`, every other take loses its status.
    The status is written in the same write as the strip, so it never
    names a take the strip did not come from."""
    raw = path.read_text(encoding="utf-8")
    data = parse_strip(raw)
    takes = data["takes"]
    if not 1 <= number <= len(takes):
        raise LookupError(f"no take {number}; this strip has {len(takes)}")
    take = takes[number - 1]
    rows = raw.split("\n")
    spans = []
    if data["strip"]:
        spans.append((data["strip"]["start"], data["strip"]["end"], []))
    if data["post"]:
        spans.append((data["post"]["start"], data["post"]["end"], []))
    for i, t in enumerate(takes, start=1):
        # The rows between its Omit markers (lines start and end): heading, then body.
        inner = rows[t["start"]:t["end"] - 1]
        body = [r for r in inner[1:] if not r.strip().lower().startswith("status:")]
        if i == number:
            body = [f"status: {IN_USE}", *body]
        spans.append((t["start"] + 1, t["end"] - 1, [inner[0], *body]))
    for start, end, new in sorted(spans, key=lambda x: -x[0]):
        rows[start - 1:end] = new
        if new:
            continue
        # Close the gap a removed block leaves, and nothing else: blank
        # lines the author left elsewhere (inside the exchange) stay.
        i = start - 1
        while 0 < i < len(rows) and rows[i - 1] == "" and rows[i] == "":
            del rows[i]
    while rows and rows[-1] == "":
        rows.pop()
    title = data["title"].split("·", 1)[-1].strip() or "Untitled"
    m = re.match(r"#\s*(\d+)", data["title"])
    number_text = m.group(1) if m else ""
    rows += ["", *omit_block("Post", take.get("postText") or ""), "",
             *strip_block(title, number_text, take["panels"]), ""]
    path.write_text("\n".join(rows), encoding="utf-8")
    return {"picked": number, "panels": len(take["panels"])}


def set_title(path: Path, title: str) -> None:
    """Rename the strip: the `# **#N · Title**` heading and the `[Strip:
    Title | number: N]` block. The number stays as it is."""
    title = " ".join(title.replace("|", "/").replace("]", ")").split())
    if not title:
        raise ValueError("a strip needs a title")
    raw = path.read_text(encoding="utf-8")
    data = parse_strip(raw)
    rows = raw.split("\n")
    for i, ln in enumerate(rows):
        m = _TITLE.match(ln)
        if m:
            number = re.match(r"#\s*(\d+)", m.group("t").replace("**", "").strip())
            rows[i] = f"# **#{number.group(1)} · {title}**" if number else f"# **{title}**"
            break
    else:
        rows[0:0] = [f"# **{title}**", ""]
        data = parse_strip("\n".join(rows))
    if data["strip"]:
        at = data["strip"]["start"] - 1
        _, opts = _strip_options(_STRIP_OPEN.match(rows[at]).group("body"))
        number = opts.get("number", "")
        rows[at] = f"[Strip: {title}" + (f" | number: {number}" if str(number) else "") + "]"
    _write(path, rows)


def set_post(path: Path, text: str) -> None:
    raw = path.read_text(encoding="utf-8")
    data = parse_strip(raw)
    rows = raw.split("\n")
    block = omit_block("Post", text)
    if data["post"]:
        rows[data["post"]["start"] - 1:data["post"]["end"]] = block
    else:
        at = (data["strip"]["start"] - 1) if data["strip"] else len(rows)
        rows[at:at] = [*block, ""]
    _write(path, rows)


# ----------------------------------------------------------------- layout

def layout_path(root: Path, stem: str) -> Path:
    return Path(root) / illus.ILLUS_DIR / f"{stem}{LAYOUT_SUFFIX}"


# Every read-modify-write of a layout file (balloon saves, line renumbering,
# hiding) holds this lock, so one never writes back another's stale copy.
_LAYOUT_LOCK = threading.RLock()


def _layout_locked(fn):
    @functools.wraps(fn)
    def run(*args, **kwargs):
        with _LAYOUT_LOCK:
            return fn(*args, **kwargs)
    return run


def hidden_keys(root: Path, stem: str) -> set[str]:
    return {str(k) for k in load_layout(root, stem).get("hidden") or []}


@_layout_locked
def set_hidden(root: Path, stem: str, key: str, hidden: bool) -> list[str]:
    """Hide a panel from the export (or show it again), by its key."""
    if not key:
        raise ValueError("a panel is hidden by its key")
    data = load_layout(root, stem)
    keys = set(data.get("hidden") or [])
    if hidden:
        keys.add(key)
    else:
        keys.discard(key)
    data["hidden"] = sorted(keys)
    p = layout_path(root, stem)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    return data["hidden"]


def load_layout(root: Path, stem: str) -> dict:
    p = layout_path(root, stem)
    if not p.exists():
        return {"panels": {}}
    data = json.loads(p.read_text(encoding="utf-8"))
    data.setdefault("panels", {})
    return data


@_layout_locked
def move_layout_line(root: Path, stem: str, key: str | None, order: list[int]) -> None:
    """After move_line: each saved box follows its line to its new number,
    so a balloon keeps its place and its tail when its line is said earlier
    or later."""
    if not key:
        return
    layout = load_layout(root, stem)
    panel = layout["panels"].get(key)
    if not panel:
        return
    new_n = {old: slot for slot, old in enumerate(order)}
    for kind in ("balloons", "sfx"):
        panel[kind] = [{**b, "n": new_n.get(b.get("n", -1), b.get("n"))} for b in panel.get(kind) or []]
    layout_path(root, stem).write_text(json.dumps(layout, indent=2), encoding="utf-8")


def renumber_layout(root: Path, stem: str, key: str | None, *, removed: int | None = None,
                    inserted: int | None = None, boxes: dict | None = None,
                    kind_from: str | None = None, kind_to: str | None = None,
                    n: int | None = None) -> dict:
    """Keep a panel's saved boxes on their lines when lines come and go.
    Boxes are keyed by line number within the panel, so removing line
    `removed` drops its boxes and moves every later box up one; inserting
    at `inserted` moves every box at or after it down one and puts `boxes`
    (what an earlier removal returned) back. A line that turns from a
    sound effect into a balloon, or back, carries its box across. Returns
    the boxes a removal took out."""
    if not key:
        return {}
    layout = load_layout(root, stem)
    panel = layout["panels"].get(key)
    if not panel:
        if inserted is None or not boxes:
            return {}
        # A panel never laid out by hand still takes the box a new line
        # comes with (a balloon added where the author double-clicked).
        panel = layout["panels"][key] = {"balloons": [], "sfx": []}
    taken: dict = {}
    for kind in ("balloons", "sfx"):
        out = []
        for b in panel.get(kind) or []:
            if removed is not None and b.get("n") == removed:
                taken[kind] = b
                continue
            if removed is not None and b.get("n", 0) > removed:
                b = {**b, "n": b["n"] - 1}
            if inserted is not None and b.get("n", 0) >= inserted:
                b = {**b, "n": b["n"] + 1}
            out.append(b)
        if inserted is not None and boxes and boxes.get(kind):
            out.append({**boxes[kind], "n": inserted})
        panel[kind] = out
    if kind_from and kind_to and n is not None:
        src, dst = ("sfx" if kind_from == "sfx" else "balloons",
                    "sfx" if kind_to == "sfx" else "balloons")
        if src != dst:
            box = next((b for b in panel.get(src) or [] if b.get("n") == n), None)
            if box:
                panel[src] = [b for b in panel[src] if b is not box]
                moved = {k: v for k, v in box.items() if k not in ("tx", "ty", "tb", "rot")}
                panel.setdefault(dst, []).append(moved)
    out_path = layout_path(root, stem)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(layout, indent=2), encoding="utf-8")
    return taken


@_layout_locked
def save_layout(root: Path, stem: str, layout: dict) -> dict:
    """The editor's balloons and sound effects. Every position is a
    fraction of the panel (0..1); anything else is a mistake, not a
    layout."""
    panels = layout.get("panels")
    if not isinstance(panels, dict):
        raise ValueError("layout.panels is a map from panel key to boxes")
    for key, boxes in panels.items():
        for box in (boxes.get("balloons") or []) + (boxes.get("sfx") or []):
            for part in [box] + ([box["j"]] if isinstance(box.get("j"), dict) else []):
                for k in ("x", "y", "w", "h"):
                    v = part.get(k)
                    if not isinstance(v, (int, float)) or not -0.5 <= v <= 1.5:
                        raise ValueError(f"panel {key}: box {k} must be a fraction of the panel")
    p = layout_path(root, stem)
    p.parent.mkdir(parents=True, exist_ok=True)
    # The page saves boxes only; which panels are hidden is kept as it was.
    hidden = load_layout(root, stem).get("hidden") or []
    p.write_text(json.dumps({"panels": panels, **({"hidden": hidden} if hidden else {})},
                            indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    return {"saved": str(p.name)}


# ----------------------------------------------------------------- checks

GROUP_WORDS = ("muslims", "christians", "hindus", "jews", "sikhs", "buddhists",
               "arabs", "indians", "pakistanis", "americans", "westerners",
               "atheists", "catholics", "protestants", "brahmins", "dalits",
               "blacks", "whites", "women", "men")
_GROUP = re.compile(r"\b(?:all\s+)?(" + "|".join(GROUP_WORDS) +
                    r")\s+(?:are|always|never|all|can't|cannot|won't|will never)\b", re.I)
_PROPHET = re.compile(r"\b(?:the\s+)?prophet(?:\s+muhammad)?\b|\bmuhammad\s*\(pbuh\)", re.I)
_HANDLE = re.compile(r"@\w{3,}")
_NUMBER = re.compile(r"\+?\d[\d\s().-]{7,}\d")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+")


def _words(s: str) -> list[str]:
    return re.findall(r"[a-z0-9']+", s.lower())


def _shared_run(a: str, b: str, n: int = 7) -> str | None:
    """A run of `n` words found in both a and b, if any."""
    wa, wb = _words(a), _words(b)
    grams = {tuple(wb[i:i + n]) for i in range(len(wb) - n + 1)}
    for i in range(len(wa) - n + 1):
        if tuple(wa[i:i + n]) in grams:
            return " ".join(wa[i:i + n])
    return None


def exchange_lines(exchange_body: str) -> list[tuple[str, str]]:
    out = []
    for row in exchange_body.split("\n"):
        m = re.match(r"^([A-Z])\s*:\s+(.+)$", row.strip())
        if m:
            out.append((m.group(1), m.group(2)))
    return out


def exchange_owner(exchange_body: str) -> str:
    """The speaker label marked `(owner)` / `(me)` in the exchange's
    speakers list: the author's own words may be quoted."""
    for row in exchange_body.split("\n"):
        m = re.match(r"^-\s*([A-Z])\s*:.*\((?:owner|me|author)\)", row.strip(), re.I)
        if m:
            return m.group(1)
    return ""


def check_strip(root: Path, data: dict, series: dict, *, final: bool = False) -> list[dict]:
    """Findings on a strip: each {level: 'stop'|'warn', where, text}. `stop`
    findings hold an export back; the author decides every `warn`."""
    out: list[dict] = []
    fmt = series.get("format") or {}
    panels = shown(data)
    cast_known = set(cast_ids(root))
    lo, hi = int(fmt.get("min_panels", 3)), int(fmt.get("max_panels", 5))
    if data["panels"] and not panels:
        out.append({"level": "stop", "where": "strip", "text": "every panel is hidden"})
    if panels and not lo <= len(panels) <= hi:
        out.append({"level": "warn", "where": "strip",
                    "text": f"{len(panels)} panels; the series uses {lo} to {hi}"})
    ex = data.get("exchange")
    private: list[str] = []
    if ex:
        owner = exchange_owner(ex["body"])
        private = [t for who, t in exchange_lines(ex["body"]) if who != owner]
    limit = int(fmt.get("max_words_per_panel", 35))
    for p in panels:
        where = f"panel {p.index + 1}"
        words = sum(len(_words(ln.text)) for ln in p.lines if ln.kind != "sfx")
        if words > limit:
            out.append({"level": "warn", "where": where,
                        "text": f"{words} words; the series keeps a panel under {limit}"})
        cast = set(p.slot.get("cast") or [])
        for c in cast - cast_known:
            out.append({"level": "warn", "where": where,
                        "text": f"cast '{c}' has no character sheet in {CAST_FILE}"})
        for ln in p.lines:
            lw = f"{where}, line {ln.n + 1}"
            if ln.speaker and speaker_cast(series, ln.speaker) not in cast:
                out.append({"level": "warn", "where": lw,
                            "text": f"{ln.speaker} speaks but is not in the panel's cast"})
            if _GROUP.search(ln.text):
                out.append({"level": "warn", "where": lw,
                            "text": "generalises about a whole group of people "
                                    "(YouTube's hate speech line); the target should be "
                                    "an idea, an act or a named individual"})
            if _PROPHET.search(ln.text) or (ln.speaker and _PROPHET.search(ln.speaker)):
                out.append({"level": "warn", "where": lw,
                            "text": "names the Prophet; no character is labelled as him"})
            for t in private:
                run = _shared_run(ln.text, t)
                if run:
                    out.append({"level": "warn", "where": lw,
                                "text": f"keeps a private person's words verbatim (\"{run}\"); reword"})
                    break
            for rx, what in ((_HANDLE, "a handle"), (_NUMBER, "a phone-like number"),
                             (_EMAIL, "an email address")):
                if rx.search(ln.text):
                    out.append({"level": "stop", "where": lw,
                                "text": f"contains {what}; real identifiers never ship"})
        if _PROPHET.search(p.slot.get("prompt") or ""):
            out.append({"level": "warn", "where": where,
                        "text": "the panel description names the Prophet"})
        if final and not p.embed:
            out.append({"level": "stop", "where": where, "text": "no art picked"})
    if data.get("post"):
        for rx, what in ((_HANDLE, "a handle"), (_NUMBER, "a phone-like number"),
                         (_EMAIL, "an email address")):
            if rx.search(data["post"]["body"]):
                out.append({"level": "stop", "where": "post",
                            "text": f"the post text contains {what}"})
    if final and not data["panels"]:
        out.append({"level": "stop", "where": "strip", "text": "no [Strip] block yet"})
    return out


# ----------------------------------------------------------------- alt text

# Directions to the image model that a reader of the alt text has no use
# for: a sentence that opens with one is dropped, a clause after ";" that
# opens with one is cut.
_ART_DIRECTION = re.compile(
    r"^\s*(keep|preserve|leave|reserve|allow|make room|no words|"
    r"open (sky|space) (fills|above)|.*\bopen space\b.*\bballoons?\b)", re.I)


def _seen(prompt: str) -> str:
    """A panel's description as a reader would want it: what is drawn,
    without the room-for-balloons and composition directions."""
    keep = []
    for sentence in re.split(r"(?<=[.!?])\s+", prompt.strip()):
        clause = sentence.split(";")[0].rstrip(" .;") if ";" in sentence else sentence.rstrip(" .")
        tail = sentence.split(";", 1)[1] if ";" in sentence else ""
        if _ART_DIRECTION.match(clause):
            continue
        if tail and not _ART_DIRECTION.match(tail):
            clause = sentence.rstrip(" .")
        keep.append(clause + ".")
    return " ".join(keep)


def alt_text(data: dict) -> str:
    """The strip as words, panel by panel (the shown panels, numbered as a
    reader sees them): what is drawn, then what is said."""
    parts = []
    for number, p in enumerate(shown(data), start=1):
        said = " ".join(
            f"Sound: {plain(ln.text)}." if ln.kind == "sfx"
            else f"Caption: {plain(ln.text)}" if ln.kind == "caption"
            else f"{ln.speaker.title()}: {plain(ln.text)}"
            for ln in p.lines)
        parts.append(f"Panel {number}. {_seen(p.slot.get('prompt', ''))} {said}".strip())
    return " ".join(parts)


# ----------------------------------------------------------- merge forms on lines
#
# A strip takes `<<old>>{{new}}` forms (filters, lenses, `revise stage`) like
# any file, with one difference: its units are the WORDS of its live lines
# (inside `[Strip]`, in panels not hidden, after the `NAME (kind):` prefix),
# never a speaker prefix, a panel tag, an embed line or an Omit section.
# One form per line at most, and a form never adds, drops or reorders a
# line, so the line identity (panel key, n) the layout file is keyed by
# never changes. The forms are reviewed on the Merge forms page and on each
# balloon in the strip editor (`forms_page.strip_forms`). `passes.paragraphs_of` gives these
# units, `passes.compose_marked_text` and the Doc writer place each form by
# its line, and `passes.final_text_from_marked` stops a resolve whose text
# would change the lines (`shape_change`).

_PARA_BREAK = re.compile(r"\n\s*\n")


def is_strip_text(text: str) -> bool:
    """True when `text` has a `[Strip]` block: a strip's forms go on its lines."""
    return any(_STRIP_OPEN.match(row) for row in (text or "").split("\n"))


def _words_at(row: str, words: str) -> int:
    """Where a line's words start in its raw row: after the prefix's colon."""
    colon = row.index(":")
    return row.index(words, colon + 1)


def live_lines(text: str, hidden=()) -> list[dict]:
    """The strip's lines a form may touch, in reading order: every line of
    every panel whose key is not in `hidden`. Each is {panel (key, or None
    for a panel with no key yet), panelIndex, n, kind, speaker, words,
    lineno (1-based), col (where the words start in the row)}."""
    data = parse_strip(text)
    if data["strip"] is None:
        return []
    rows = text.split("\n")
    hidden = set(hidden or ())
    out = []
    for p in data["panels"]:
        if p.key and p.key in hidden:
            continue
        for ln in p.lines:
            out.append({"panel": p.key, "panelIndex": p.index, "n": ln.n,
                        "kind": ln.kind, "speaker": ln.speaker, "words": ln.text,
                        "lineno": ln.lineno,
                        "col": _words_at(rows[ln.lineno - 1], ln.text)})
    return out


def find_line(text: str, panel: str | None, n: int,
              panel_index: int | None = None) -> dict | None:
    """The live line (as `live_lines` gives it, hidden or not) with this
    identity: panel key and place, or the panel's index when it has no key."""
    for line in live_lines(text):
        same_panel = (line["panel"] == panel if panel
                      else line["panelIndex"] == panel_index)
        if same_panel and line["n"] == n:
            return line
    return None


_TAG_IN_WORDS = re.compile(r"\[[A-Za-z][\w ]*:|\[/[A-Za-z]")


def has_tag(words: str) -> bool:
    """True when `words` carry a bracketed tag (`[Footnote: …]`,
    `[Judgment: …]`, `[/Omit]`): a balloon holds only words."""
    return bool(_TAG_IN_WORDS.search(words or ""))


def find_recorded(text: str, where: dict) -> dict | None:
    """The live line a staged form recorded (`line_identity`): its panel and
    place, and still the same speaker and kind, so a line that took another
    one's number (a line deleted or moved above it) is not taken for it."""
    line = find_line(text, where.get("panel"), int(where["n"]),
                     where.get("panelIndex"))
    if line is None:
        return None
    if (where.get("speaker") is not None
            and line["speaker"].upper() != str(where["speaker"]).upper()):
        return None
    if where.get("kind") and line["kind"] != where["kind"]:
        return None
    return line


def line_identity(line: dict, at: int = 0) -> dict:
    """What a staged form records of its line (`metadata.strip`): enough to
    find it again and to show it (panel, speaker), and `at`, where the form's
    old words start inside the line's words."""
    return {"panel": line["panel"], "panelIndex": line["panelIndex"],
            "n": line["n"], "speaker": line["speaker"], "kind": line["kind"],
            "at": at}


def offset_of(text: str, line: dict, at: int = 0) -> int:
    """The character offset in `text` of a line's words (plus `at`)."""
    rows = text.split("\n")
    return sum(len(r) + 1 for r in rows[:line["lineno"] - 1]) + line["col"] + at


def paragraph_at(text: str, pos: int) -> tuple[int, str]:
    """(k, before): `pos` lies in the k-th blank-line paragraph of `text`
    (1-based, as `revisions._paragraphs` counts them), and `before` is that
    paragraph's text up to `pos`."""
    k, start = 0, 0
    for m in list(_PARA_BREAK.finditer(text)) + [None]:
        end = m.start() if m else len(text)
        chunk = text[start:end]
        if chunk.strip():
            k += 1
            lead = len(chunk) - len(chunk.lstrip())
            if start <= pos <= end:
                return k, text[start + lead:pos]
        if m is None:
            break
        start = m.end()
    raise ValueError(f"offset {pos} is outside the text")


def shape(text: str) -> list[tuple[str, list[tuple[str, str]]]]:
    """The strip's lines without their words: per panel (key, or #index),
    each line's kind and speaker."""
    data = parse_strip(text)
    return [(p.key or f"#{p.index}",
             [(ln.kind, ln.speaker.upper()) for ln in p.lines])
            for p in data["panels"]]


def shape_change(before: str, after: str) -> str | None:
    """What a landing would change about a strip's lines, said for the
    author, or None when every line keeps its speaker, its kind and its
    place. A form may change a balloon's words, never a speaker, a panel,
    or the number or order of a panel's lines: the balloon layout is keyed
    by those."""
    if not is_strip_text(before):
        return None
    if not is_strip_text(after):
        return "the strip block would be gone"
    a, b = shape(before), shape(after)
    if [k for k, _ in a] != [k for k, _ in b]:
        return (f"the strip's panels would change (from {len(a)} to "
                f"{len(b)}, or their order)")
    for i, ((_, la), (_, lb)) in enumerate(zip(a, b), 1):
        if len(la) != len(lb):
            return (f"panel {i} has {len(la)} line(s) and would have "
                    f"{len(lb)}")
        for n, (x, y) in enumerate(zip(la, lb), 1):
            if x != y:
                return (f"panel {i}, line {n} is {_said(x)} and would be "
                        f"{_said(y)}")
    return None


def _said(kind_speaker: tuple[str, str]) -> str:
    kind, speaker = kind_speaker
    if not speaker:
        return f"a {kind}"
    return f"said by {speaker}" if kind == "speech" else f"{speaker}'s {kind}"


def shape_message(rel: str, change: str) -> str:
    return (f"{rel}: {change}. A form on a comic strip may change only the "
            f"words of a balloon; the speaker, the panel and the number and "
            f"order of its lines stay, because the balloon layout is keyed by "
            f"them. Nothing was landed: change that line in the strip editor, "
            f"or rule the form again.")
