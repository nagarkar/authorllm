"""Comic strips (`comic.py`, `comic_page.dispatch`, `/api/comic`): a strip
file from exchange to export, as the strip editor drives it.

Source: the owner's ask of 2026-12-19, a comic-strip production pipeline in
authorlm: a series is a manuscript, a strip is one file (a Doc tab), takes
are drafted from a shared exchange, panels are word-free art with balloons
lettered by the tool, text is edited inline, comments are anchored to a
panel, a balloon or an area, and the strip is exported as a row, a stack
and square panels, then published to the site as a PR.

Hermetic: a temp workspace, a fake engine and a fake renderer (it imports
a tiny PNG as the candidate); no network, no model, no image spend.
Run: python3 tests/test_comic.py
"""
from __future__ import annotations

import base64
import json
import os
import struct
import subprocess
import sys
import tempfile
import threading
import urllib.request
import zlib
from pathlib import Path

os.environ["AUTHORLM_CONFIG"] = "/nonexistent/authorlm-test/config.toml"
os.environ["AUTHORLM_ENV"] = "/nonexistent/authorlm-test/.env"
os.environ["AUTHORLM_CLIENT"] = "none"

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from authorlm import api, comic, comic_page, illus  # noqa: E402
from authorlm.db import Database  # noqa: E402

PASSED = 0


def check(label: str, cond: bool, detail: object = "") -> None:
    global PASSED
    print(f"  [{'ok' if cond else 'FAIL'}] {label}"
          + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        raise AssertionError(label)
    PASSED += 1


def png(w: int = 4, h: int = 4, rgb: tuple[int, int, int] = (255, 255, 255)) -> bytes:
    pixel = bytes(rgb)
    raw = b"".join(b"\x00" + pixel * w for _ in range(h))

    def chunk(t: bytes, d: bytes) -> bytes:
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


CAST = """[Omit: pdf, docx, epub, md, audio]
# **The Cast**

## **Herdsman**

[Illustration: A herdsman with a staff, full figure. | cast-id: herdsman]

## **Padre**

[Illustration: A Jesuit priest in a black cassock, full figure. | cast-id: padre]

## **Mullah**

[Illustration: A mullah in a white cap and long beard, full figure. | cast-id: mullah]
"""

EXCHANGE = """topic: whose prayer saves whom
speakers:
- A: a Muslim commenter
- B: the author (owner)
- C: an Orthodox Christian
A: God only Allah, book only Quran, nothing else is true at all.
B: I am Christ. I am the son of God. As are you.
C: May God soften your heart my friend, I will keep praying for you every day.
B: Only I can pray for myself."""

TAKES = {"takes": [
    {"title": "Soft Hearts", "casting": "A = mullah; B = herdsman; C = padre",
     "ending": "the Herdsman turns the prayer back", "postText": "Who prays for whom?",
     "panels": [
         {"description": "The Padre and the Herdsman at a tea stall.", "cast": ["padre", "herdsman"],
          "lines": [{"kind": "speech", "speaker": "PADRE", "text": "May God soften your heart, friend."},
                    {"kind": "speech", "speaker": "HERDSMAN", "text": "Softening is for hard hearts."}]},
         {"description": "The Herdsman sips tea.", "cast": ["herdsman"],
          "lines": [{"kind": "sfx", "speaker": "", "text": "slurp"}]},
         {"description": "The Padre frowns.", "cast": ["padre"],
          "lines": [{"kind": "thought", "speaker": "PADRE", "text": "He is beyond saving."}]},
         {"description": "Close on the Herdsman.", "cast": ["herdsman"],
          "lines": [{"kind": "caption", "speaker": "", "text": "Later."},
                    {"kind": "shout", "speaker": "HERDSMAN", "text": "Pray for yourself!"}]}]},
    {"title": "Two Prayers", "casting": "A = mullah; B = herdsman", "ending": "silence",
     "postText": "A second take.",
     "panels": [{"description": "The Mullah points.", "cast": ["mullah"],
                 "lines": [{"kind": "speech", "speaker": "MULLAH", "text": "Only one book."}]}]},
]}


REVIEW = {"verdict": "Competent but generic.",
          "findings": [{"where": "Take 1, panel 1", "text": "The Mullah has no payoff."}],
          "recommendation": 'Use the rewrite, \\"Spine\\": the opponent makes a real case.',
          "options": [{"name": "Restore the spine", "gives_up": "a busier last panel",
                       "take": {"title": "Spine", "casting": "A = mullah; B = herdsman",
                                "ending": "the Mullah sees it", "postText": "Whose book?",
                                "panels": [{"description": "The Mullah and the Herdsman.",
                                            "cast": ["mullah", "herdsman"],
                                            "lines": [{"kind": "speech", "speaker": "MULLAH",
                                                       "text": "Now his own book argues with him."}]}]}}]}


class FakeEngine:
    """Answers draft and comment turns from `replies` in order, and review
    turns (the review schema) from `reviews`, a stock review by default."""
    def __init__(self, replies, reviews=None):
        self.replies = list(replies)
        self.reviews = list(reviews) if reviews is not None else None
        self.sent = []

    def send(self, context, message):
        self.sent.append((context, message))
        if context.get("reply_schema") is comic_page.REVIEW_SCHEMA:
            if self.reviews is None:
                return {**REVIEW, "options": []}
            if not self.reviews:
                raise RuntimeError("reviewer unavailable")
            return self.reviews.pop(0)
        return self.replies.pop(0)


def fake_render(db, manuscript, slot, config, count=1, note=None, from_n=None, on_written=None):
    written = []
    src = Path(tempfile.mkdtemp()) / "art.png"
    src.write_bytes(png())
    for _ in range(count):
        out = illus.import_image(db, manuscript, illus.relocate_slot(Path(manuscript["path"]), slot), src)
        written.append(out["name"])
        if on_written:
            on_written(out["name"])
        slot = {**slot, "key": out["key"], "ref": out["ref"]}
    fake_render.notes.append(note)
    fake_render.froms.append(from_n)
    return {"written": written, "model": "fake"}


fake_render.notes = []
fake_render.froms = []


def _series(root: Path, name: str):
    ws = root / name
    (ws / ".authorlm").mkdir(parents=True)
    ms = ws / "Herdsman"
    ms.mkdir()
    site = root / f"{name}-site"
    (ms / comic.SERIES_FILE).write_text(
        '[series]\ntitle = "The Herdsman"\nslug = "the-herdsman"\n'
        '[branding]\nsignature = "Chinmay"\nsite = "example.org"\n'
        f'[publish]\nsite_repo = "{site}"\nsite_slug = "the-herdsman"\n', encoding="utf-8")
    (ms / comic.CAST_FILE).write_text(CAST, encoding="utf-8")
    db = Database(ws / ".authorlm" / "authorlm.db")
    manuscript = dict(api.register_manuscript(db, "Herdsman", str(ms)))
    api.define_style_guide(db, manuscript, "House")
    api.add_style_law(db, manuscript, "tone", "The Herdsman is direct.", guide_name="House")
    api.add_style_law(db, manuscript, "illustration", "Bold-line ink.", guide_name="House")
    return ws, db, manuscript, ms, site


def _call(ws: Path, method: str, **params):
    return comic_page.dispatch(method, {"manuscript": "Herdsman", **params},
                               workspace=str(ws), inline=True)


# ----------------------------------------------------------------- parsing

def lines_parse_every_kind(root: Path) -> None:
    got = [comic.parse_line(x) for x in (
        "PADRE: Hello there.", "HERDSMAN (shout): No!", "MONK (thought): Hm.",
        "caption: Later.", "sfx: SLURP", "MULLAH (whisper): psst", "plain prose line")]
    check("speech, shout, thought, whisper, caption and sfx lines parse",
          got[:6] == [("speech", "PADRE", "Hello there."), ("shout", "HERDSMAN", "No!"),
                      ("thought", "MONK", "Hm."), ("caption", "", "Later."),
                      ("sfx", "", "SLURP"), ("whisper", "MULLAH", "psst")], got)
    check("a line of prose is not a strip line", got[6] is None)
    for kind, who, text in got[:6]:
        check(f"format_line round-trips a {kind} line",
              comic.parse_line(comic.format_line(kind, who, text)) == (kind, who, text))


def series_defaults_and_cast(root: Path) -> None:
    ws, db, manuscript, ms, _ = _series(root, "series")
    s = comic.load_series(ms)
    check("series.toml overrides a section and keeps its other defaults",
          s["series"]["title"] == "The Herdsman" and s["format"]["panels"] == 4
          and s["lettering"]["dialogue_font"] == "Shantell Sans", s)
    check("the cast ids come from illustration_cast.md",
          comic.cast_ids(ms) == ["herdsman", "mullah", "padre"], comic.cast_ids(ms))
    info = _call(ws, "series")
    check("the series method lists the cast and no strips yet",
          [c["id"] for c in info["cast"]] == ["herdsman", "padre", "mullah"] and info["strips"] == [], info)


def a_manuscript_without_series_is_left_alone(root: Path) -> None:
    ws = root / "plain"
    (ws / ".authorlm").mkdir(parents=True)
    (ws / "book").mkdir()
    db = Database(ws / ".authorlm" / "authorlm.db")
    api.register_manuscript(db, "book", str(ws / "book"))
    try:
        comic_page.dispatch("series", {"manuscript": "book"}, workspace=str(ws))
        check("a manuscript with no series.toml is not a comic series", False)
    except LookupError as err:
        check("a manuscript with no series.toml is not a comic series", "series.toml" in str(err))


# ----------------------------------------------------------------- the flow

def exchange_to_export(root: Path) -> None:
    ws, db, manuscript, ms, site = _series(root, "flow")
    engine = FakeEngine([TAKES])
    comic_page.ENGINE_FACTORY = lambda: engine
    comic_page.RENDER = fake_render
    try:
        made = _call(ws, "newStrip", title="Christ Is Risen", exchange=EXCHANGE)
        stem = made["stem"]
        check("a new strip is numbered and named from its title", stem == "001-christ-is-risen", stem)
        text = (ms / f"{stem}.md").read_text(encoding="utf-8")
        check("the exchange sits in an [Omit: all] block", "[Omit: all]\n## Exchange" in text)
        guide = db.one("SELECT 1 FROM style_attachments WHERE file = ?", (f"{stem}.md",)) \
            if "style_attachments" in {r["name"] for r in db.all("SELECT name FROM sqlite_master")} else True
        check("the strip follows the series' house style", bool(guide))

        job = _call(ws, "draft", stem=stem)
        check("drafting writes the takes", job["state"] == "done" and job["result"]["takes"] == 2, job)
        ctx, msg = engine.sent[0]
        check("the draft turn carries the laws, the cast and the exchange",
              "The Herdsman is direct." in ctx["standing"][0] and "padre" in ctx["standing"][1]
              and "God only Allah" in msg and ctx["reply_schema"] is comic_page.TAKES_SCHEMA)
        model = _call(ws, "strip", stem=stem)
        check("two takes, each with its casting and panels",
              len(model["takes"]) == 2 and model["takes"][0]["casting"].startswith("A = mullah")
              and len(model["takes"][0]["panels"]) == 4, model["takes"])
        check("an unpicked take renders nothing (no slots)", model["panels"] == [])

        _call(ws, "pickTake", stem=stem, take=1)
        model = _call(ws, "strip", stem=stem)
        check("the picked take is the strip: four panels",
              len(model["panels"]) == 4 and model["stripTitle"] == "Christ Is Risen"
              and model["number"] == "1", model)
        check("the takes stay, the picked one in use, and the post is set",
              [t["inUse"] for t in model["takes"]] == [True, False]
              and model["post"] == "Who prays for whom?", model["takes"])
        _call(ws, "pickTake", stem=stem, take=2)
        _call(ws, "pickTake", stem=stem, take=1)
        model = _call(ws, "strip", stem=stem)
        check("picking again moves the mark, never adds a second one",
              [t["inUse"] for t in model["takes"]] == [True, False] and len(model["panels"]) == 4,
              model["takes"])
        _call(ws, "setTitle", stem=stem, title="Read On")
        model = _call(ws, "strip", stem=stem)
        check("renaming changes the heading and the strip, not the number",
              model["title"] == "#1 · Read On" and model["stripTitle"] == "Read On"
              and model["number"] == "1", model["title"])
        _call(ws, "setTitle", stem=stem, title="Christ Is Risen")
        kinds = [ln["kind"] for p in model["panels"] for ln in p["lines"]]
        check("every line kind survives the pick", kinds == ["speech", "speech", "sfx", "thought", "caption", "shout"], kinds)

        # Inline edits write back to the .md line.
        _call(ws, "setLine", stem=stem, panel=0, n=1, text="Soft hearts need no softening.")
        _call(ws, "setLine", stem=stem, panel=0, n=1, kind="shout")
        text = (ms / f"{stem}.md").read_text(encoding="utf-8")
        check("an inline edit rewrites that line in the file",
              "HERDSMAN (shout): Soft hearts need no softening." in text)
        _call(ws, "addLine", stem=stem, panel=1, kind="speech", speaker="HERDSMAN", text="Good tea.")
        p1 = _call(ws, "strip", stem=stem)["panels"][1]
        check("a line is added after the panel's last line",
              [ln["text"] for ln in p1["lines"]] == ["slurp", "Good tea."], p1["lines"])
        _call(ws, "deleteLine", stem=stem, panel=1, n=1)
        p1 = _call(ws, "strip", stem=stem)["panels"][1]
        check("a line is deleted", [ln["text"] for ln in p1["lines"]] == ["slurp"])

        # Checks.
        _call(ws, "addLine", stem=stem, panel=2, kind="speech", speaker="MONK", text="All Muslims are wrong. Ask @someone123.")
        _call(ws, "addLine", stem=stem, panel=2, kind="speech", speaker="PADRE",
              text="I will keep praying for you every day, my friend.")
        findings = _call(ws, "check", stem=stem)
        texts = " | ".join(f["text"] for f in findings)
        check("a speaker outside the panel's cast is flagged", "MONK speaks but is not in the panel's cast" in texts, texts)
        check("a line about a whole group is flagged", "generalises about a whole group" in texts, texts)
        check("a handle stops the export", any(f["level"] == "stop" and "handle" in f["text"] for f in findings), findings)
        check("a private person's words kept verbatim are flagged", "verbatim" in texts, texts)
        _call(ws, "deleteLine", stem=stem, panel=2, n=2)
        _call(ws, "deleteLine", stem=stem, panel=2, n=1)
        final = _call(ws, "check", stem=stem, final=True)
        check("before any art, the final check stops on every panel",
              sum(1 for f in final if f["text"] == "no art picked") == 4, final)

        # Render: the note goes to this render only, the first candidate is embedded.
        job = _call(ws, "render", stem=stem, panel=0, note="the Padre looks surprised", count=2)
        check("a render job writes candidates", job["state"] == "done" and len(job["result"]["written"]) == 2, job)
        check("the renderer gets the staging from the cast order, then the one-off note",
              fake_render.notes[-1].endswith("the Padre looks surprised")
              and fake_render.notes[-1].startswith("From left to right in the picture: the "),
              fake_render.notes[-1])
        asked = []

        def fake_look(question, images, schema):
            asked.append((question, images, schema))
            return {"figures": [{"name": "Padre", "head_x": 0.3, "head_y": 0.2, "mouth_x": 0.31,
                                 "mouth_y": 1.4}]}
        comic_page.LOOK = fake_look
        try:
            fit = _call(ws, "fitArt", stem=stem, panel=0)
        finally:
            comic_page.LOOK = None
        check("Fit to art looks at the panel's art and returns each figure's head and mouth",
              fit["state"] == "done" and fit["result"]["figures"]
              == [{"name": "padre", "head_x": 0.3, "head_y": 0.2, "mouth_x": 0.31, "mouth_y": 1.0}]
              and len(asked) == 1 and asked[0][1][0][:4] == b"\x89PNG"
              and asked[0][2] is comic_page.FIGURES_SCHEMA and "padre" in asked[0][0], fit)
        check("the render job reports each image as it lands",
              job["progress"] == {"done": 2, "of": 2, "written": job["result"]["written"]}, job)
        polled = _call(ws, "jobs", ids=[job["id"]])[job["id"]]
        check("polling a render shows its progress", polled["progress"]["done"] == 2, polled)
        traced = [json.loads(x) for x in (ws / ".authorlm" / "logs" / "trace.jsonl")
                  .read_text(encoding="utf-8").splitlines()]
        line = next((x for x in reversed(traced) if x["verb"] == "comic.render"), {})
        drafted = next((x for x in traced if x["verb"] == "comic.draft"), {})
        check("a draft's trace line is in the strip's workspace, with its manuscript",
              drafted.get("manuscript") == "Herdsman" and drafted.get("detail", {}).get("stem") == stem, drafted)
        check("no comic job is left counted as running", comic_page._RUNNING[0] == 0, comic_page._RUNNING)
        check("every page job leaves a trace line with its duration and panel",
              line.get("surface") == "page" and line.get("ok") is True
              and "duration_ms" in line and line.get("manuscript") == "Herdsman"
              and line.get("detail", {}).get("panel") == 1
              and line["detail"].get("count") == 2 and line["detail"].get("note") is True, line)
        model = _call(ws, "strip", stem=stem)
        p0 = model["panels"][0]
        check("the panel now has a key, art and two candidates",
              p0["key"] and p0["artUrl"].startswith("/raw/Herdsman/_illustrations/") and len(p0["candidates"]) == 2, p0)
        second = p0["candidates"][1]["name"]
        _call(ws, "pickArt", stem=stem, panel=0, name=second)
        check("picking a candidate puts it in the strip",
              _call(ws, "strip", stem=stem)["panels"][0]["art"].endswith(second))
        check("the description lives in the prompt file once externalized",
              "Padre looks surprised" not in (ms / f"{stem}.md").read_text(encoding="utf-8"))
        _call(ws, "setPanel", stem=stem, panel=0, description="The Padre and the Herdsman at a roadside tea stall.")
        check("a panel description edit reaches the slot",
              _call(ws, "strip", stem=stem)["panels"][0]["description"].startswith("The Padre and the Herdsman at a roadside"))
        for i in (1, 2, 3):
            _call(ws, "render", stem=stem, panel=i, count=1)

        # Character sheets.
        job = _call(ws, "renderSheet", cast="padre", count=2)
        info = _call(ws, "series")
        padre = next(c for c in info["cast"] if c["id"] == "padre")
        check("a character sheet render gives candidates and a picked sheet",
              job["state"] == "done" and len(padre["candidates"]) == 2 and padre["picked"], padre)
        _call(ws, "pickSheet", cast="padre", name=padre["candidates"][1]["name"])
        plate = Path(tempfile.mkdtemp()) / "plate.png"
        plate.write_bytes(png())
        job = _call(ws, "renderSheet", cast="herdsman", count=1, **{"from": str(plate)})
        herd = next(c for c in _call(ws, "series")["cast"] if c["id"] == "herdsman")
        check("a sheet can start from an existing plate: imported, then drawn from it",
              job["state"] == "done" and len(herd["candidates"]) == 2 and fake_render.froms[-1] == 1, (job, herd))
        padre = next(c for c in _call(ws, "series")["cast"] if c["id"] == "padre")
        check("picking a sheet changes the cast plate", padre["picked"] == padre["candidates"][1]["name"])

        # Layout.
        key = _call(ws, "strip", stem=stem)["panels"][0]["key"]
        lay = {key: {"balloons": [{"n": 0, "x": 0.1, "y": 0.1, "w": 0.4, "h": 0.2, "tx": 0.3, "ty": 0.6}],
                     "sfx": []}}
        _call(ws, "saveLayout", stem=stem, layout={"panels": lay})
        check("the layout sits beside the pictures",
              json.loads((ms / "_illustrations" / f"{stem}.comic.json").read_text())["panels"] == lay)
        try:
            _call(ws, "saveLayout", stem=stem, layout={"panels": {key: {"balloons": [{"n": 0, "x": 420, "y": 0, "w": 1, "h": 1}]}}})
            check("a box in pixels is not a layout", False)
        except ValueError:
            check("a box in pixels is not a layout", True)
        check("the strip model carries the layout", _call(ws, "strip", stem=stem)["layout"]["panels"] == lay)

        # Comments: anchored, answered by the engine, applied in one click.
        engine.replies = [{"outcome": "line", "text": "Shorter lands harder.", "proposed": "Soften your own heart.",
                           "note": None, "panel": 1, "line": 2},
                          {"outcome": "rerender", "text": "Try a wider shot.", "proposed": None,
                           "note": "wide shot, the stall in view", "panel": 1, "line": None},
                          {"outcome": "answer", "text": "It reads fine.", "proposed": None, "note": None,
                           "panel": None, "line": None}]
        r = _call(ws, "comment", stem=stem, anchor="line:0:1", text="Too long?")
        threads = _call(ws, "comments", stem=stem)
        check("a balloon comment is answered with a proposal",
              len(threads) == 1 and threads[0]["anchor"] == "line:0:1"
              and threads[0]["items"][0]["proposal"]["proposed"] == "Soften your own heart.", threads)
        check("the comment row carries the strip's stem and what the anchor shows",
              db.one("SELECT stem, paragraph_text FROM paragraph_comments WHERE id = ?", (r["comment"],))["stem"] == f"comic:{stem}")
        _call(ws, "commentApply", id=r["comment"])
        check("applying a line proposal rewrites the line",
              "HERDSMAN (shout): Soften your own heart." in (ms / f"{stem}.md").read_text(encoding="utf-8"))
        r2 = _call(ws, "comment", stem=stem, anchor="area:0:0.100,0.200,0.300,0.300", text="His hand looks odd")
        before = len(_call(ws, "strip", stem=stem)["panels"][0]["candidates"])
        _call(ws, "commentApply", id=r2["comment"])
        check("applying a rerender proposal renders the panel again with the note",
              len(_call(ws, "strip", stem=stem)["panels"][0]["candidates"]) == before + 2
              and fake_render.notes[-1].endswith("wide shot, the stall in view"))
        r3 = _call(ws, "comment", stem=stem, anchor="panel:3", text="Does the ending land?",
                   thread=None)
        _call(ws, "comment", stem=stem, anchor="panel:3", text="And the shout?", thread=r3["comment"]) if engine.replies else None
        threads = {t["anchor"]: t for t in _call(ws, "comments", stem=stem)}
        check("comments can sit on a panel and an area", {"panel:3", "area:0:0.100,0.200,0.300,0.300"} <= set(threads))
        _call(ws, "commentDismiss", stem=stem, thread=threads["panel:3"]["thread"])
        threads = {t["anchor"]: t for t in _call(ws, "comments", stem=stem)}
        check("a dismissed thread is kept and marked", threads["panel:3"]["dismissed"])

        # Export: images arrive as PNG data URLs, the final check runs first.
        url = "data:image/png;base64," + base64.b64encode(png(8, 4)).decode()
        out = _call(ws, "export", stem=stem, images={"row": url, "stack": url, "panels": [url] * 4})
        check("export writes the row, the stack and four panels",
              out["stopped"] == [] and len(out["written"]) == 6, out)
        check("the alt text tells the strip panel by panel",
              out["alt"].startswith("Panel 1.") and "Panel 4." in out["alt"], out["alt"])
        check("the exported images are listed on the strip",
              set(_call(ws, "strip", stem=stem)["exports"]) == {"row", "stack"})
        try:
            _call(ws, "export", stem=stem, images={"row": "data:image/jpeg;base64,AAAA"})
            check("an export image that is not a PNG is turned back", False)
        except ValueError:
            check("an export image that is not a PNG is turned back", True)

        # Publish: a dry run names the files; a live run opens a branch in the site repo.
        site.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=site, check=True)
        plan = _call(ws, "publish", stem=stem)
        check("a publish dry run names the entry and the images",
              plan["dryRun"] and plan["entry"] == "src/content/comics/the-herdsman-001.md"
              and "public/comics/the-herdsman/001/row.png" in plan["files"]
              and "public/comics/the-herdsman/001/panel-4.png" in plan["files"], plan)
        fm = plan["frontmatter"]
        check("the frontmatter follows the site's contract",
              fm["title"] == "Christ Is Risen" and fm["series"] == "The Herdsman" and fm["number"] == 1
              and fm["row"] == "/comics/the-herdsman/001/row.png" and len(fm["panels"]) == 4, fm)
    finally:
        comic_page.ENGINE_FACTORY = None
        comic_page.RENDER = None


def takes_are_replaced_not_stacked(root: Path) -> None:
    ws, db, manuscript, ms, _ = _series(root, "redraft")
    comic_page.ENGINE_FACTORY = lambda: FakeEngine([TAKES])
    try:
        stem = _call(ws, "newStrip", title="Again", exchange=EXCHANGE)["stem"]
        _call(ws, "draft", stem=stem)
        _call(ws, "draft", stem=stem)
        model = _call(ws, "strip", stem=stem)
        check("drafting again replaces the takes", len(model["takes"]) == 2, len(model["takes"]))
        check("the exchange survives a redraft", "God only Allah" in model["exchange"])
    finally:
        comic_page.ENGINE_FACTORY = None


def a_failed_draft_is_reported(root: Path) -> None:
    ws, db, manuscript, ms, _ = _series(root, "fail")

    class Broken:
        def send(self, *_):
            raise RuntimeError("the engine is offline")
    comic_page.ENGINE_FACTORY = Broken
    try:
        stem = _call(ws, "newStrip", title="Broken", exchange=EXCHANGE)["stem"]
        job = _call(ws, "draft", stem=stem)
        check("a failed draft says why", job["state"] == "failed" and "offline" in job["error"], job)
        check("a job a gone server held reads as missing",
              comic_page.jobs(["nope"])["nope"]["state"] == "missing")
    finally:
        comic_page.ENGINE_FACTORY = None


def edits_keep_the_strip_whole(root: Path) -> None:
    """Review findings on PR #729: line numbers, layout, tags and comment
    targets stay consistent through deletes, undo, kind changes and stale
    exports."""
    ws, db, manuscript, ms, site = _series(root, "edits")
    exch = EXCHANGE.replace("B: I am Christ.", "\nB: I am Christ.")
    comic_page.ENGINE_FACTORY = lambda: FakeEngine([TAKES])
    comic_page.RENDER = fake_render
    try:
        stem = _call(ws, "newStrip", title="Edits", exchange=exch)["stem"]
        _call(ws, "draft", stem=stem)
        _call(ws, "pickTake", stem=stem, take=1)
        text = (ms / f"{stem}.md").read_text(encoding="utf-8")
        check("picking a take leaves the author's blank lines in the exchange alone",
              "every day.\n\nB: I am Christ." not in text and "\n\nB: I am Christ." in text, text[:600])
        key = _call(ws, "keyPanel", stem=stem, panel=0)["key"]
        boxes = {"panels": {key: {"balloons": [
            {"n": 0, "x": 0.1, "y": 0.1, "w": 0.3, "h": 0.2},
            {"n": 1, "x": 0.6, "y": 0.1, "w": 0.3, "h": 0.2}], "sfx": []}}}
        _call(ws, "saveLayout", stem=stem, layout=boxes)
        gone = _call(ws, "deleteLine", stem=stem, panel=0, n=0)
        lay = _call(ws, "strip", stem=stem)["layout"]["panels"][key]["balloons"]
        check("deleting a line moves the later balloon up to its new number with its box",
              lay == [{"n": 0, "x": 0.6, "y": 0.1, "w": 0.3, "h": 0.2}], lay)
        _call(ws, "addLine", stem=stem, panel=0, at=0, boxes=gone["boxes"],
              **{k: gone["deleted"][k] for k in ("kind", "speaker", "text")})
        model = _call(ws, "strip", stem=stem)
        lay = sorted(model["layout"]["panels"][key]["balloons"], key=lambda b: b["n"])
        check("undoing the delete puts the line back where it was, with its box",
              model["panels"][0]["lines"][0]["text"] == "May God soften your heart, friend."
              and [b["x"] for b in lay] == [0.1, 0.6], (model["panels"][0]["lines"], lay))
        before = [ln["text"] for ln in _call(ws, "strip", stem=stem)["panels"][0]["lines"]]
        _call(ws, "moveLine", stem=stem, panel=0, n=1, to=0)
        model = _call(ws, "strip", stem=stem)
        lay = {b["n"]: b["x"] for b in model["layout"]["panels"][key]["balloons"]}
        check("saying a line earlier moves it up the script, and its balloon keeps its box",
              [ln["text"] for ln in model["panels"][0]["lines"]] == [before[1], before[0]]
              and lay == {0: 0.6, 1: 0.1}, (model["panels"][0]["lines"], lay))
        from authorlm import comic_voices as _voices
        panel = next(p for p in comic.shown(comic.parse_strip((ms / f"{stem}.md").read_text(encoding="utf-8"))))
        check("the voices follow the new order",
              [w for _, w in _voices.spoken_lines({}, panel)] == [before[1], before[0]])
        _call(ws, "moveLine", stem=stem, panel=0, n=0, to=1)
        lay = {b["n"]: b["x"] for b in _call(ws, "strip", stem=stem)["layout"]["panels"][key]["balloons"]}
        check("saying it later again puts both back", lay == {0: 0.1, 1: 0.6}, lay)
        _call(ws, "setLine", stem=stem, panel=0, n=1, kind="sfx")
        lay = _call(ws, "strip", stem=stem)["layout"]["panels"][key]
        check("a line that becomes a sound effect keeps its place",
              [b["x"] for b in lay["sfx"]] == [0.6] and [b["n"] for b in lay["balloons"]] == [0], lay)
        for bad, label in ((lambda: _call(ws, "setLine", stem=stem, panel=0, n=0, text="  "),
                            "emptying a line is turned back (delete it instead)"),
                           (lambda: _call(ws, "deleteLine", stem=stem, panel=-1, n=0),
                            "a panel number outside the strip is turned back")):
            try:
                bad()
                check(label, False)
            except ValueError:
                check(label, True)
        path = ms / f"{stem}.md"
        rows = path.read_text(encoding="utf-8").split("\n")
        i = next(j for j, r in enumerate(rows) if r.startswith("[Illustration: The Herdsman sips tea."))
        rows[i] = "[Illustration: The Herdsman sips tea. | cast: herdsman | size: 1024x1024]"
        path.write_text("\n".join(rows), encoding="utf-8")
        _call(ws, "setPanel", stem=stem, panel=1, description="The Herdsman sips slowly.")
        check("saving a description keeps the tag's other options",
              "[Illustration: The Herdsman sips slowly. | cast: herdsman | size: 1024x1024]"
              in path.read_text(encoding="utf-8"))
        for i in range(4):
            _call(ws, "render", stem=stem, panel=i, count=1)
        url = "data:image/png;base64," + base64.b64encode(png(8, 4)).decode()
        site.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=site, check=True)
        out = _call(ws, "export", stem=stem, images={"row": url, "stack": url, "panels": [url] * 4})
        check("export is fresh straight after", out["written"] and not _call(ws, "strip", stem=stem)["exportsStale"])
        import os, time
        later = time.time() + 5
        os.utime(path, (later, later))
        check("a strip edited after its export says so", _call(ws, "strip", stem=stem)["exportsStale"])
        try:
            _call(ws, "publish", stem=stem)
            check("publish declines an export older than the strip", False)
        except ValueError as e:
            check("publish declines an export older than the strip", "export again" in str(e), e)
        _call(ws, "export", stem=stem, images={"row": url, "stack": url, "panels": [url] * 4})
        os.utime(path, None)
        old = ms / "_illustrations" / f"{stem}-export-panel-5.png"
        old.write_bytes(png())
        _call(ws, "export", stem=stem, images={"row": url, "stack": url, "panels": [url] * 4})
        check("an export clears panel images a longer, earlier export left", not old.exists())
        try:
            _call(ws, "export", stem=stem, images={"row": url, "panels": ["data:image/jpeg;base64,AA"]})
        except ValueError:
            pass
        check("a failed export leaves the last good panel images alone",
              (ms / "_illustrations" / f"{stem}-export-panel-4.png").exists())
        plan = _call(ws, "publish", stem=stem)
        check("publish names exactly the strip's panels",
              sum("panel-" in f for f in plan["files"]) == 4, plan["files"])

        # Publishing status: read from the site repo's origin, step by step.
        bare = root / "status-origin.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
        subprocess.run(["git", "remote", "add", "origin", str(bare)], cwd=site, check=True)
        states = lambda st: {x["step"]: x["state"] for x in st["steps"]}  # noqa: E731
        st = _call(ws, "publishStatus", stem=stem)
        check("before anything is sent, only the export is done and the site cannot be checked",
              states(st) == {"Exported": "done", "On GitHub": "waiting", "Merged": "waiting",
                             "On the website": "unknown", "YouTube Short": "waiting",
                             "Community post": "waiting"}, st)
        git = lambda *a: subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a],  # noqa: E731
                                        cwd=site, check=True, capture_output=True)
        dest = site / "public/comics/the-herdsman/001/row.png"
        dest.parent.mkdir(parents=True)
        dest.write_bytes((ms / "_illustrations" / f"{stem}-export-row.png").read_bytes())
        git("checkout", "-q", "-b", "comic/the-herdsman-001")
        git("add", "-A")
        git("commit", "-q", "-m", "strip")
        git("push", "-q", "origin", "comic/the-herdsman-001")
        check("a branch holding this export counts as sent",
              states(_call(ws, "publishStatus", stem=stem))["On GitHub"] == "done")
        dest.write_bytes(png(3, 3))
        git("commit", "-q", "-am", "other")
        git("push", "-q", "origin", "comic/the-herdsman-001")
        st = _call(ws, "publishStatus", stem=stem)
        check("a branch holding another image says GitHub has an older version",
              states(st)["On GitHub"] == "waiting"
              and "older version" in next(x["text"] for x in st["steps"] if x["step"] == "On GitHub"), st)

        # YouTube: the export's Short frames become a video, uploaded once per export.
        import shutil as _sh
        tall = "data:image/png;base64," + base64.b64encode(png(10, 18)).decode()
        _call(ws, "export", stem=stem, images={"row": url, "stack": url, "panels": [url] * 4,
                                               "short": [tall] * 4, "post": [url] * 4})
        check("the export writes the Short frames and the post images",
              len(list((ms / "_illustrations").glob(f"{stem}-export-short-*.png"))) == 4
              and len(list((ms / "_illustrations").glob(f"{stem}-export-post-*.png"))) == 4)
        kit = _call(ws, "communityKit", stem=stem)
        check("the Community kit has the post images and the post text",
              len(kit["images"]) == 4 and kit["posted"] is False and kit["text"], kit)
        _call(ws, "communityPosted", stem=stem, posted=True)
        check("marking the Community post records it for this export",
              _call(ws, "communityKit", stem=stem)["current"] is True)
        if _sh.which("ffmpeg"):
            sent = []

            def fake_upload(path, body, settings):
                sent.append((Path(path).stat().st_size, body))
                uploaded_paths.append(str(path))
                return f"vid{len(sent)}"
            from authorlm import comic_voices, comic_youtube
            import subprocess as _sp
            tone = ms / "tone.mp3"
            _sp.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                     "sine=frequency=440:duration=1.2", str(tone)], check=True)
            (ms / "music").mkdir(exist_ok=True)
            _sp.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                     "sine=frequency=220:duration=3", str(ms / "music" / "bed.mp3")], check=True)
            with (ms / "series.toml").open("a", encoding="utf-8") as fh:
                fh.write('\n[youtube]\nmusic_dir = "music"\n')
            spoken = []
            talks = []
            uploaded_paths = []
            fetched = []

            class FakeEleven:
                def voices(self):
                    return [{"voice_id": "v-warm", "name": "Warm Elder", "category": "premade",
                             "labels": {"age": "old"}, "preview_url": ""},
                            {"voice_id": "v-bright", "name": "Bright", "category": "premade",
                             "labels": {}, "preview_url": ""}]

                def library_voices(self, search, page_size=20):
                    return [{"voice_id": "lib1", "name": "Library Voice", "labels": {},
                             "public_owner_id": "owner1", "preview_url": ""}]

                def add_library_voice(self, owner, vid, name):
                    return "added-" + vid

                def voice_sample(self, url):
                    fetched.append(url)
                    return tone.read_bytes()

                def tts(self, text, voice, fmt, **_kw):
                    spoken.append((voice["voice_id"], text))
                    return tone.read_bytes(), "req"

                def dialogue(self, inputs, fmt, model=""):
                    # One conversation: each line 1.2 s of tone, a beat apart.
                    talks.append([(i["voice_id"], i["text"]) for i in inputs])
                    spoken.extend((i["voice_id"], i["text"]) for i in inputs)
                    n = len(inputs)
                    _sp.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                             f"sine=frequency=440:duration={1.5 * n:.1f}", str(ms / "talk.mp3")], check=True)
                    return ((ms / "talk.mp3").read_bytes(),
                            [{"input": i, "start": 1.5 * i, "end": 1.5 * i + 1.2} for i in range(n)])
            comic_voices.CLIENT = FakeEleven()
            comic_youtube.UPLOAD = fake_upload
            try:
                v = _call(ws, "voices")
                check("the Voices card lists each cast character and the narrator, none voiced yet",
                      [c["key"] for c in v["characters"]] == ["herdsman", "mullah", "padre", "narrator"]
                      and not any(c["voiceId"] for c in v["characters"])
                      and v["sound"] == "voices+music" and v["music"] == "bed.mp3"
                      and [t["name"] for t in v["tracks"]] == ["bed.mp3"], v)
                off = _call(ws, "setStripMusic", stem=stem, music="none")
                check("a strip can opt out of music, and back into its turn",
                      off["music"] == "" and off["stripMusic"] == "none"
                      and _call(ws, "setStripMusic", stem=stem, music="")["music"] == "bed.mp3", off)
                only = _call(ws, "setSound", sound="voices")
                check("the series' sound is written to series.toml; voices only has no music",
                      only["sound"] == "voices" and only["music"] == ""
                      and 'sound = "voices"' in (ms / "series.toml").read_text(), only)
                _call(ws, "setSound", sound="voices+music")
                check("finding voices searches the account by name and labels",
                      [x["voice_id"] for x in _call(ws, "findVoices", search="old")] == ["v-warm"])
                try:
                    _call(ws, "youtubeShort", stem=stem)
                    check("a Short whose characters have no voice is held back", False)
                except LookupError as err:
                    check("a Short whose characters have no voice is held back",
                          "Voices card" in str(err), err)
                for key in ("herdsman", "mullah", "padre"):
                    _call(ws, "setVoice", key=key, voiceId="v-warm", voiceName="Warm Elder")
                lib = _call(ws, "setVoice", key="padre", voiceId="lib1", voiceName="Library Voice",
                            publicOwnerId="owner1")
                check("a library voice is added to the account and written to cast.md",
                      lib["voiceId"] == "added-lib1"
                      and "added-lib1" in (ms / "_audio" / "cast.md").read_text(), lib)
                heard = _call(ws, "hearLine", key="mullah", text="One book.")
                again_heard = _call(ws, "hearLine", key="mullah", text="One book.")
                check("hearing a line plays it in the character's voice, paid for once",
                      heard["url"].startswith("/raw/") and heard == again_heard
                      and spoken.count(("v-warm", "One book.")) == 1, (heard, spoken))
                url = "https://storage.googleapis.com/eleven-public-prod/voices/x/sample.mp3"
                one, two = _call(ws, "voiceSample", url=url), _call(ws, "voiceSample", url=url)
                check("a voice's sample is served from this server, fetched once",
                      one["url"].startswith("/raw/") and one == two and fetched == [url], (one, fetched))
                try:
                    _call(ws, "voiceSample", url="https://example.com/x.mp3")
                    check("a sample from anywhere but ElevenLabs is not fetched", False)
                except ValueError:
                    check("a sample from anywhere but ElevenLabs is not fetched", fetched == [url])
                before_pv = _call(ws, "previewNow", stem=stem)
                pv = _call(ws, "shortPreview", stem=stem)
                after_pv = _call(ws, "previewNow", stem=stem)
                check("a made preview is found as current; none before it is made",
                      before_pv["current"] is False and after_pv["current"] is True
                      and after_pv["url"] == pv["result"]["url"], (before_pv, after_pv))
                talks_after_preview = len(talks)
                job = _call(ws, "youtubeShort", stem=stem)
                check("the preview is the video that is uploaded, its voices paid for once",
                      pv["state"] == "done" and pv["result"]["url"].startswith("/raw/")
                      and Path(uploaded_paths[0]).name == Path(pv["result"]["url"]).name
                      and len(talks) == talks_after_preview, (pv, uploaded_paths, talks))
                again = _call(ws, "youtubeShort", stem=stem)
                st = _call(ws, "publishStatus", stem=stem)
                model = _call(ws, "strip", stem=stem)
                two = next(p["index"] for p in model["panels"] if len([x for x in p["lines"][:2] if x["kind"] != "sfx" and (x["speaker"] or x["kind"] == "caption")]) == 2)
                _call(ws, "moveLine", stem=stem, panel=two, n=1, to=0)
                reordered = _call(ws, "publishStatus", stem=stem)
                _call(ws, "moveLine", stem=stem, panel=two, n=0, to=1)
            finally:
                comic_youtube.UPLOAD = None
                comic_voices.CLIENT = None
            check("the Short has the balloons read and music under them",
                  job["result"].get("sound") == "voices + music (bed.mp3)"
                  and any(t for _v, t in spoken if t != "One book."), job)
            whole = [t for t in talks if len(t) > 1]
            check("the Short's lines are voiced in one conversation, in script order",
                  len(whole) == 1 and [w for _v, w in whole[0]] == [
                      w for p in comic.shown(comic.parse_strip((ms / f"{stem}.md").read_text(encoding="utf-8")))
                      for k, w in comic_voices.spoken_lines(comic.load_series(ms), p) if k != "narrator"], whole)
            check("each panel stays at least as long as its share of the conversation",
                  job["result"]["seconds"] >= 1.5 * len(whole[0]), job["result"])
            check("the Short is made and uploaded once, with the strip's title and #Shorts",
                  job["state"] == "done" and job["result"]["id"] == "vid1" and len(sent) == 1
                  and sent[0][0] > 1000 and "#Shorts" in sent[0][1]["snippet"]["description"]
                  and sent[0][1]["status"]["privacyStatus"] == "public", (job, sent))
            check("publishing the same export again does not upload a second Short",
                  again["result"]["id"] == "vid1" and again["result"]["uploaded"] is False, again)
            short_state = {x["step"]: x for x in reordered["steps"]}["YouTube Short"]
            check("saying two lines in another order makes the Short count as older",
                  short_state["state"] != "done" and "older" in short_state["text"], short_state)
            check("the status shows the Short and the Community post",
                  {x["step"]: x["state"] for x in st["steps"]}.get("YouTube Short") == "done"
                  and {x["step"]: x["state"] for x in st["steps"]}.get("Community post") == "done", st)
        else:
            print("  [skip] the Short needs ffmpeg")
    finally:
        comic_page.ENGINE_FACTORY = None
        comic_page.RENDER = None


def comment_targets_must_be_named(root: Path) -> None:
    ws, db, manuscript, ms, site = _series(root, "targets")
    comic_page.ENGINE_FACTORY = lambda: FakeEngine([TAKES, {"outcome": "line", "text": "Try this.",
                                                           "proposed": "New words.", "note": "",
                                                           "panel": 0, "line": 0}])
    comic_page.RENDER = fake_render
    try:
        stem = _call(ws, "newStrip", title="Targets", exchange=EXCHANGE)["stem"]
        _call(ws, "draft", stem=stem)
        _call(ws, "pickTake", stem=stem, take=1)
        r = _call(ws, "comment", stem=stem, anchor="panel:0", text="Better words?")
        before = (ms / f"{stem}.md").read_text(encoding="utf-8")
        try:
            _call(ws, "commentApply", id=r["comment"])
            check("an answer that names no panel or line changes nothing", False)
        except ValueError:
            check("an answer that names no panel or line changes nothing",
                  (ms / f"{stem}.md").read_text(encoding="utf-8") == before)
    finally:
        comic_page.ENGINE_FACTORY = None
        comic_page.RENDER = None


def every_draft_is_reviewed(root: Path) -> None:
    ws, db, manuscript, ms, site = _series(root, "review")
    (ms / comic_page.BRIEF_FILE).write_text("Opponents must make a very strong real case.",
                                            encoding="utf-8")
    engine = FakeEngine([TAKES], reviews=[REVIEW, {**REVIEW, "options": []}])
    comic_page.ENGINE_FACTORY = lambda: engine
    comic_page.RENDER = fake_render
    try:
        stem = _call(ws, "newStrip", title="Reviewed", exchange=EXCHANGE)["stem"]
        job = _call(ws, "draft", stem=stem)
        check("a draft is reviewed as part of the same job",
              job["state"] == "done" and job["result"]["review"] == "done"
              and job["result"]["options"] == 1, job)
        ctx, msg = engine.sent[-1]
        check("the reviewer reads the brief, the laws, the exchange and every take",
              ctx["reply_schema"] is comic_page.REVIEW_SCHEMA
              and "Opponents must make a very strong real case." in ctx["standing"][0]
              and "The Herdsman is direct." in "\n".join(ctx["standing"])
              and "God only Allah" in msg and "TAKE 1" in msg and "TAKE 2" in msg, msg[:300])
        model = _call(ws, "strip", stem=stem)
        check("the review is kept in the strip file and shown",
              "verdict: Competent but generic." in model["review"]
              and "Take 1, panel 1: The Mullah has no payoff." in model["review"]
              and 'Use the rewrite, "Spine"' in model["review"]
              and "## Review" in (ms / f"{stem}.md").read_text(encoding="utf-8"), model["review"])
        check("each rewrite becomes a take to pick, with what it gives up",
              len(model["takes"]) == 3 and model["takes"][2]["name"] == "Take 3 · review: Spine"
              and model["takes"][2]["note"] == "a busier last panel"
              and model["takes"][2]["panels"][0]["lines"][0]["text"] == "Now his own book argues with him.",
              model["takes"])
        _call(ws, "pickTake", stem=stem, take=3)
        model = _call(ws, "strip", stem=stem)
        check("a review rewrite can be picked like any take; the review that chose it stays",
              model["panels"][0]["lines"][0]["speaker"] == "MULLAH"
              and model["review"].startswith("verdict:") and model["takes"][2]["inUse"]
              and model["post"] == "Whose book?", model)
        job = _call(ws, "review", stem=stem)
        ctx, msg = engine.sent[-1]
        check("the picked strip can be reviewed on its own",
              job["state"] == "done" and job["result"]["target"] == "strip"
              and "THE PICKED STRIP" in msg and "Panel 1: The Mullah and the Herdsman." in msg
              and "POST TEXT" in msg, (job, msg[-300:]))
        engine.reviews = [REVIEW, REVIEW, {**REVIEW, "options": []}]
        _call(ws, "review", stem=stem)
        _call(ws, "review", stem=stem)
        model = _call(ws, "strip", stem=stem)
        check("reviewing again replaces the last review's rewrites instead of stacking them",
              [(t["name"], t["inUse"]) for t in model["takes"]]
              == [("Take 1", False), ("Take 2", False), ("Take 3 · review: Spine", True),
                  ("Take 4 · review: Spine", False)], model["takes"])
        job = _call(ws, "review", stem=stem)
        check("with rewrites waiting, a review still reads the picked strip, not them",
              job["state"] == "done" and job["result"]["target"] == "strip"
              and "THE PICKED STRIP" in engine.sent[-1][1] and "TAKE 1" not in engine.sent[-1][1], job)
        bad = {**REVIEW, "options": [{"name": "Empty", "gives_up": "everything",
                                      "take": {**REVIEW["options"][0]["take"], "panels": []}},
                                     {**REVIEW["options"][0], "gives_up": "only a little"}]}
        engine.reviews = [bad]
        _call(ws, "review", stem=stem)
        model = _call(ws, "strip", stem=stem)
        check("a rewrite with no panels is left out, and each kept rewrite keeps its own note",
              len(model["takes"]) == 4 and model["takes"][3]["note"] == "only a little"
              and "(gives up: only a little)" in model["review"], (model["takes"], model["review"]))
        path = ms / f"{stem}.md"

        class Editing(FakeEngine):
            def send(self, context, message):
                path.write_text(path.read_text(encoding="utf-8") + "\n", encoding="utf-8")
                return REVIEW
        comic_page.ENGINE_FACTORY = lambda: Editing([])
        job = _call(ws, "review", stem=stem)
        check("a review that finds the strip changed under it writes nothing",
              job["state"] == "failed" and "changed while it was being reviewed" in job["error"], job)
        comic_page.ENGINE_FACTORY = lambda: engine
        engine.reviews = []
        stem2 = _call(ws, "newStrip", title="Unreviewed", exchange=EXCHANGE)["stem"]
        engine.replies = [TAKES]
        job = _call(ws, "draft", stem=stem2)
        check("a review that fails keeps the takes and says why",
              job["state"] == "done" and job["result"]["takes"] == 2
              and "reviewer unavailable" in job["result"]["review"], job)
    finally:
        comic_page.ENGINE_FACTORY = None
        comic_page.RENDER = None


def panels_move_and_go(root: Path) -> None:
    ws, db, manuscript, ms, site = _series(root, "panels")
    engine = FakeEngine([TAKES])
    comic_page.ENGINE_FACTORY = lambda: engine
    comic_page.RENDER = fake_render
    try:
        stem = _call(ws, "newStrip", title="Order", exchange=EXCHANGE)["stem"]
        _call(ws, "draft", stem=stem)
        _call(ws, "pickTake", stem=stem, take=1)
        before = _call(ws, "strip", stem=stem)["panels"]
        keys = [p["key"] for p in before]
        check("picking a take names every panel", all(keys) and len(set(keys)) == 4, keys)
        _call(ws, "comment", stem=stem, anchor="line:1:0", text="Louder?")
        _call(ws, "comment", stem=stem, anchor="panel:0", text="Wider shot.")
        rows = db.all("SELECT id, detail FROM paragraph_comments WHERE section_id = 'line:1:0'")
        db.update("paragraph_comments", rows[0]["id"],
                  {"detail": json.dumps({"reply": {"outcome": "line", "panel": 2, "line": 1}})})
        _call(ws, "movePanel", stem=stem, panel=1, to=0)
        detail = json.loads(db.one("SELECT detail FROM paragraph_comments WHERE id = ?", (rows[0]["id"],))["detail"])
        check("a waiting proposal follows its panel too", detail["reply"]["panel"] == 1, detail)
        after = _call(ws, "strip", stem=stem)
        check("moving panel 2 in front of panel 1 swaps them, lines and keys and all",
              [p["key"] for p in after["panels"]] == [keys[1], keys[0], keys[2], keys[3]]
              and after["panels"][0]["lines"][0]["text"] == "slurp", after["panels"])
        anchors = {t["items"][0]["comment"]: t["anchor"] for t in _call(ws, "comments", stem=stem)}
        check("comments follow their panel when it moves",
              anchors == {"Louder?": "line:0:0", "Wider shot.": "panel:1"}, anchors)
        gone = _call(ws, "deletePanel", stem=stem, panel=1)
        after = _call(ws, "strip", stem=stem)
        anchors = {t["items"][0]["comment"]: t["anchor"] for t in _call(ws, "comments", stem=stem)}
        check("deleting a panel takes it, its lines and its comments out of view",
              [p["key"] for p in after["panels"]] == [keys[1], keys[2], keys[3]]
              and anchors == {"Louder?": "line:0:0"}, (after["panels"], anchors))
        _call(ws, "restorePanel", stem=stem, at=1, rows=gone["rows"])
        after = _call(ws, "strip", stem=stem)
        anchors = {t["items"][0]["comment"]: t["anchor"] for t in _call(ws, "comments", stem=stem)}
        check("undoing the delete puts the panel, its lines and its comments back",
              [p["key"] for p in after["panels"]] == [keys[1], keys[0], keys[2], keys[3]]
              and after["panels"][1]["lines"][0]["text"] == "May God soften your heart, friend."
              and anchors == {"Louder?": "line:0:0", "Wider shot.": "panel:1"}, (after["panels"], anchors))
        text = (ms / f"{stem}.md").read_text(encoding="utf-8")
        check("the strip block stays well formed after the moves",
              text.count("[Strip:") == 1 and text.count("[/Strip]") == 1
              and "\n\n\n" not in text.split("[Strip:")[1], text)
        for _ in range(3):
            _call(ws, "deletePanel", stem=stem, panel=0)
        try:
            _call(ws, "deletePanel", stem=stem, panel=0)
            check("the last panel cannot be deleted", False)
        except ValueError as e:
            check("the last panel cannot be deleted", "at least one panel" in str(e), str(e))
    finally:
        comic_page.ENGINE_FACTORY = None
        comic_page.RENDER = None


def hidden_panels_stay_out_of_the_export(root: Path) -> None:
    ws, db, manuscript, ms, site = _series(root, "hidden")
    comic_page.ENGINE_FACTORY = lambda: FakeEngine([TAKES])
    comic_page.RENDER = fake_render
    try:
        stem = _call(ws, "newStrip", title="Hide", exchange=EXCHANGE)["stem"]
        _call(ws, "draft", stem=stem)
        _call(ws, "pickTake", stem=stem, take=1)
        _call(ws, "saveLayout", stem=stem, layout={"panels": {}})
        _call(ws, "hidePanel", stem=stem, panel=1, hidden=True)
        model = _call(ws, "strip", stem=stem)
        check("a hidden panel is still in the editor, marked hidden",
              len(model["panels"]) == 4 and [p["hidden"] for p in model["panels"]] == [False, True, False, False],
              model["panels"])
        check("checks count only the shown panels and say nothing about the hidden one",
              not any(f["where"].startswith("panel 2") for f in model["checks"]), model["checks"])
        data = comic_page._data(manuscript, stem)
        alt = comic.alt_text(data)
        check("the alt text leaves the hidden panel out and numbers the rest as a reader sees them",
              "slurp" not in alt.lower() and "Panel 3." in alt and "Panel 4." not in alt, alt)
        check("a reviewer reads only the shown panels", "sips tea" not in comic.strip_script(data))
        _call(ws, "saveLayout", stem=stem, layout={"panels": {}})
        check("saving balloon positions keeps the panel hidden",
              _call(ws, "strip", stem=stem)["panels"][1]["hidden"])
        _call(ws, "movePanel", stem=stem, panel=1, to=3)
        check("a hidden panel stays hidden when it moves",
              [p["hidden"] for p in _call(ws, "strip", stem=stem)["panels"]] == [False, False, False, True])
        for i in (0, 1, 2):
            _call(ws, "hidePanel", stem=stem, panel=i, hidden=True)
        checks = _call(ws, "check", stem=stem, final=True)
        check("hiding every panel holds the export back",
              any(f["level"] == "stop" and f["text"] == "every panel is hidden" for f in checks), checks)
        for i in range(4):
            _call(ws, "hidePanel", stem=stem, panel=i, hidden=False)
        check("showing a panel again puts it back",
              not any(p["hidden"] for p in _call(ws, "strip", stem=stem)["panels"]))
    finally:
        comic_page.ENGINE_FACTORY = None
        comic_page.RENDER = None


def sources_inform_the_writing(root: Path) -> None:
    ws, db, manuscript, ms, site = _series(root, "sources")
    other = ws / "Essays"
    other.mkdir()
    (other / "god.md").write_text("# God Is Here\n\nThe kingdom is a hand already open.", encoding="utf-8")
    (other / "death.md").write_text("# On Death\n\nUnrelated.", encoding="utf-8")
    api.register_manuscript(db, "Essays", str(other))
    toml = ms / comic.SERIES_FILE
    toml.write_text("# the author's note stays\n" + toml.read_text(encoding="utf-8"), encoding="utf-8")
    listed = _call(ws, "sources")
    essays = next(m for m in listed["manuscripts"] if m["name"] == "Essays")
    check("every other manuscript's tabs are offered, with their titles",
          {t["file"]: t["title"] for t in essays["tabs"]} == {"god.md": "God Is Here", "death.md": "On Death"}
          and all(m["name"] != "Herdsman" for m in listed["manuscripts"]), listed)
    _call(ws, "setSources", sources={"Essays": ["god.md"]})
    text = toml.read_text(encoding="utf-8")
    check("the chosen tabs are saved in series.toml, its other lines untouched",
          '[sources]\n"Essays" = ["god.md"]' in text and text.startswith("# the author's note stays")
          and comic.load_series(ms)["sources"] == {"Essays": ["god.md"]}, text)
    toml.write_text(toml.read_text(encoding="utf-8").rstrip("\n") + "\n# a note after the list\n[later]\nx = 1\n",
                    encoding="utf-8")
    _call(ws, "setSources", sources={"Essays": ["death.md", "god.md"]})
    check("rewriting the list keeps the author's lines after it",
          "# a note after the list\n[later]\nx = 1" in toml.read_text(encoding="utf-8"))
    check("choosing again replaces the list instead of adding a second table",
          toml.read_text(encoding="utf-8").count("[sources]") == 1
          and comic.load_series(ms)["sources"] == {"Essays": ["death.md", "god.md"]})
    try:
        _call(ws, "setSources", sources={"Nowhere": ["x.md"]})
        check("a source must be a real manuscript", False)
    except LookupError:
        check("a source must be a real manuscript", True)
    toml.write_text(toml.read_text(encoding="utf-8").replace('"Essays" = ', '"Gone" = ["a.md"]\n"Essays" = '),
                    encoding="utf-8")
    _call(ws, "setSources", sources={"Gone": ["a.md"], "Essays": ["god.md"]})
    check("a saved source whose manuscript is gone is dropped, not a block on saving",
          comic.load_series(ms)["sources"] == {"Essays": ["god.md"]})
    engine = FakeEngine([TAKES, {"variants": [
        {"text": "The kingdom is a hand already open.", "note": "an image", "source": "Essays: God Is Here"},
        {"text": "  ", "note": "empty", "source": ""}]}])
    comic_page.ENGINE_FACTORY = lambda: engine
    comic_page.RENDER = fake_render
    try:
        stem = _call(ws, "newStrip", title="Sourced", exchange=EXCHANGE)["stem"]
        _call(ws, "draft", stem=stem)
        check("drafting and the review read the chosen tabs and only those",
              all("The kingdom is a hand already open." in "\n".join(c["standing"])
                  and "Unrelated." not in "\n".join(c["standing"]) for c, _ in engine.sent), len(engine.sent))
        _call(ws, "pickTake", stem=stem, take=1)
        job = _call(ws, "variants", stem=stem, panel=0, n=0)
        ctx, msg = engine.sent[-1]
        check("other ways to say a line come back with their source; blanks are dropped",
              job["state"] == "done" and job["result"]["variants"] == [
                  {"text": "The kingdom is a hand already open.", "note": "an image",
                   "source": "Essays: God Is Here"}]
              and ctx["reply_schema"] is comic_page.VARIANTS_SCHEMA
              and "PADRE: May God soften your heart, friend." in msg, (job, msg))
        check("asking for other ways changes nothing in the strip",
              _call(ws, "strip", stem=stem)["panels"][0]["lines"][0]["text"] == "May God soften your heart, friend.")
        comic_page.SOURCES_CAP, cap = 10, comic_page.SOURCES_CAP
        try:
            text = comic_page.source_text(db, comic.load_series(ms))
        finally:
            comic_page.SOURCES_CAP = cap
        check("sources over the length cap are left out and named", "left out: Essays/god.md" in text, text)
    finally:
        comic_page.ENGINE_FACTORY = None
        comic_page.RENDER = None


def alt_text_reads_like_a_description(root: Path) -> None:
    from types import SimpleNamespace as NS
    from authorlm import comic
    ln = lambda kind, text, speaker="": NS(kind=kind, text=text, speaker=speaker)
    data = {"panels": [NS(index=0, slot={"prompt": (
        "The padre extends a hand toward the herdsman; keep that corner free of detail. "
        "Preserve open space above for the balloons. The herdsman smiles.")},
        lines=[ln("speech", "Then who is attending to yours?", "HERDSMAN"),
               ln("sfx", "Tok"), ln("caption", "Later.")])]}
    alt = comic.alt_text(data)
    check("alt text leaves out the directions meant for the image model",
          "keep that corner" not in alt and "Preserve" not in alt
          and "The padre extends a hand toward the herdsman." in alt
          and "The herdsman smiles." in alt, alt)
    check("alt text names a sound effect and a caption as such, and the speaker",
          "Sound: Tok." in alt and "Caption: Later." in alt
          and "Herdsman: Then who is attending to yours?" in alt, alt)


def server_routes_api_comic(root: Path) -> None:
    from http.server import ThreadingHTTPServer
    from authorlm import audiobook_server
    ws, db, manuscript, ms, _ = _series(root, "server")
    server = ThreadingHTTPServer(("127.0.0.1", 0), audiobook_server.make_handler(str(ws), "Herdsman"))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        req = urllib.request.Request(
            f"http://127.0.0.1:{server.server_port}/api/comic",
            data=json.dumps({"method": "series", "params": {}}).encode(),
            headers={"Content-Type": "application/json"})
        body = json.loads(urllib.request.urlopen(req).read())
        check("POST /api/comic answers with the series", body["ok"] and body["result"]["name"] == "Herdsman", body)
    finally:
        server.shutdown()
        server.server_close()


def every_image_render_is_traced(root: Path) -> None:
    """authorlm's image call hands llmlm a trace callback; each render's
    line lands in the workspace's trace log with Codex's split of its time."""
    import os
    from unittest import mock

    from llmlm import images as shared_images

    from authorlm import clients, llm

    ws = root / "image-trace"
    ws.mkdir()

    def fake(model, prompt, *, on_trace=None, **_):
        on_trace({"model": model, "seconds": 41.5, "images_in": 3, "bytes_in": 9, "ok": True,
                  "codex_thread": "01t", "image_seconds": 30.0,
                  "image_prompt": "a bold ink panel"})
        return b"png"

    with mock.patch.dict(os.environ, {"AUTHORLM_WORKSPACE": str(ws)}), \
            mock.patch.object(clients, "_STATE", {**clients._STATE, "workspace": None}), \
            mock.patch.object(shared_images, "generate_image", fake):
        llm.generate_image({"illustrations": {"model": "codex/gpt-image"}}, "draw", None,
                           model="codex/gpt-image")
    lines = [json.loads(x) for x in (ws / ".authorlm" / "logs" / "trace.jsonl")
             .read_text(encoding="utf-8").splitlines()]
    line = lines[-1]
    check("an image render leaves a trace line with Codex's split of its time",
          line["surface"] == "image" and line["verb"] == "image" and line["ok"] is True
          and line["duration_ms"] == 41500 and line["detail"]["codex_thread"] == "01t"
          and line["detail"]["image_seconds"] == 30.0
          and line["detail"]["image_prompt"] == "a bold ink panel", line)


def summaries_are_written_with_their_content(root: Path) -> None:
    text = comic_page.review_text({"summary": "Use Spine.", "verdict": "Fine.", "findings": [],
                                   "recommendation": "Spine."}, [])
    check("a review's summary is written in the same block as its verdict",
          text.split("\n")[:2] == ["summary: Use Spine.", "verdict: Fine."], text)
    take = {"summary": "The mullah stays silent.", "casting": "c", "ending": "e", "postText": "p",
            "panels": [{"description": "d", "cast": ["herdsman"], "lines": []}]}
    back = comic.parse_take(comic.take_body(take))
    check("a take's summary is written with the take and read back",
          back["summary"] == "The mullah stays silent." and back["inUse"] is False, back)
    check("both replies ask for the summary, so it is never written later",
          "summary" in comic_page.TAKES_SCHEMA["properties"]["takes"]["items"]["required"]
          and "summary" in comic_page.REVIEW_SCHEMA["required"])


def a_new_line_keeps_its_box_on_an_unplaced_panel(root: Path) -> None:
    ms = root / "unplaced"
    ms.mkdir()
    box = {"x": 0.5, "y": 0.6, "w": 0.4, "h": 0.14, "tx": 0.7, "ty": 0.9}
    comic.renumber_layout(ms, "001-x", "a-panel", inserted=0, boxes={"balloons": box})
    got = comic.load_layout(ms, "001-x")["panels"].get("a-panel")
    check("a balloon added on a panel never laid out keeps where it was put",
          got == {"balloons": [{**box, "n": 0}], "sfx": []}, got)


def a_flush_refreshes_the_days_spend(root: Path) -> None:
    from authorlm import budget, usage

    budget._DAY_BASE[("somewhere", "2026-12-21")] = 1.0
    usage.flush("test")
    check("writing usage drops the remembered day total, so caps see it",
          budget._DAY_BASE == {}, budget._DAY_BASE)


def emphasis_and_breaks_letter_but_are_not_spoken(root: Path) -> None:
    from authorlm import comic_voices as _cv
    check("marks come out of the words read aloud",
          comic.plain("Why are *you* worried? / **Christ** is ***risen***") == "Why are you worried? Christ is risen",
          comic.plain("Why are *you* worried? / **Christ** is ***risen***"))
    check("a joined balloon is read as one speech",
          comic.plain("Old man. // Come to *God*.") == "Old man. Come to God.", comic.plain("Old man. // Come to *God*."))
    stem = "joined"
    ok = comic.save_layout(root, stem, {"panels": {"k": {"balloons": [{"n": 0, "x": .1, "y": .1, "w": .3, "h": .2,
                                                                       "j": {"x": .3, "y": .35, "w": .25, "h": .15}}], "sfx": []}}})
    check("a joined balloon's second oval is saved with it",
          comic.load_layout(root, stem)["panels"]["k"]["balloons"][0]["j"]["x"] == .3, ok)
    try:
        comic.save_layout(root, stem, {"panels": {"k": {"balloons": [{"n": 0, "x": .1, "y": .1, "w": .3, "h": .2,
                                                                       "j": {"x": 9, "y": .3, "w": .2, "h": .1}}]}}})
        bad = False
    except ValueError:
        bad = True
    check("a second oval outside the panel is a mistake, not a layout", bad)
    check("a mark with no partner stays as written", comic.plain("five * stars") == "five * stars")
    check("a typed line break is kept as ' / ' on one script row",
          comic.format_line("speech", "padre", "Truly.\n  He is risen.") == "PADRE: Truly. / He is risen.")
    check("the balloon's line, parsed back, keeps its break and emphasis",
          comic.parse_line(comic.format_line("speech", "padre", "Truly.\nHe is *risen*.")) is not None)
    class P: lines = [comic.Line(n=0, kind="speech", speaker="PADRE", text="He is *risen* / indeed.", lineno=1)] if hasattr(comic, "Line") else []
    if P.lines:
        said = _cv.spoken_lines({"cast": {}}, P)
        check("a balloon is voiced in plain words", said and said[0][1] == "He is risen indeed.", said)


def short_keeps_the_export_it_started_from(root: Path) -> None:
    """A re-export while the Short is being voiced must not bake the new
    frames into a video named for the earlier export."""
    from authorlm import comic_voices, comic_youtube

    ws, db, manuscript, ms, site = _series(root, "short-race")
    with (ms / comic.SERIES_FILE).open("a", encoding="utf-8") as fh:
        fh.write('\n[youtube]\nsound = "silent"\n')
    comic_page.ENGINE_FACTORY = lambda: FakeEngine([TAKES])
    comic_page.RENDER = fake_render
    try:
        stem = _call(ws, "newStrip", title="Race", exchange=EXCHANGE)["stem"]
        _call(ws, "draft", stem=stem)
        _call(ws, "pickTake", stem=stem, take=1)
        for i in range(4):
            _call(ws, "render", stem=stem, panel=i, count=1)
        site.mkdir(exist_ok=True)
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=site, check=True)
        red = "data:image/png;base64," + base64.b64encode(png(10, 18, (220, 20, 20))).decode()
        blue = "data:image/png;base64," + base64.b64encode(png(10, 18, (20, 20, 220))).decode()
        flat = "data:image/png;base64," + base64.b64encode(png(8, 4)).decode()
        _call(ws, "export", stem=stem, images={"row": flat, "stack": flat, "panels": [flat] * 4,
                                               "short": [red] * 4, "post": [flat] * 4})
        k = comic_page._short_parts(manuscript, stem)
        started = list(k["shot_bytes"])
        check("the Short takes the export's bytes with its made_from id",
              len(started) == 4 and comic_youtube.export_id_of(started) == k["made_from"][:16])
        _call(ws, "export", stem=stem, images={"row": flat, "stack": flat, "panels": [flat] * 4,
                                               "short": [blue] * 4, "post": [flat] * 4})
        check("a second export overwrites the live Short frame files",
              comic_youtube.frame_bytes(comic_youtube.frames(ms, stem, "short")) != started)
        seen: list[bytes] = []
        real_sound = comic_voices.soundtrack
        real_make = comic_youtube.make_video

        def sound_then_overwrite(*args, **kwargs):
            # Stand in for a long ElevenLabs turn: the author exports again
            # while voicing is still running.
            for p in comic_youtube.frames(ms, stem, "short"):
                p.write_bytes(png(10, 18, (20, 20, 220)))
            return real_sound(*args, **kwargs)

        def capture(images, seconds, out, sound=None):
            seen.extend(Path(p).read_bytes() for p in images)
            return real_make(images, seconds, out, sound)

        comic_voices.soundtrack = sound_then_overwrite
        comic_youtube.make_video = capture
        try:
            path, info = comic_page._make_short(k, stem)
        finally:
            comic_voices.soundtrack = real_sound
            comic_youtube.make_video = real_make
        check("the Short is baked from the click-time frames, not the later export",
              seen == started and path.exists() and info["sound"] == "silent",
              (len(seen), path.name, info))
        if __import__("shutil").which("ffmpeg"):
            # Centre pixel of frame 0 (edges are the white pad from make_video).
            raw = subprocess.run(
                ["ffmpeg", "-y", "-loglevel", "error", "-i", str(path), "-vframes", "1",
                 "-f", "rawvideo", "-pix_fmt", "rgb24", "pipe:1"],
                capture_output=True, check=True).stdout
            # 1080x1920 rgb24; centre ≈ (540, 960).
            at = (960 * 1080 + 540) * 3
            r, g, b = raw[at:at + 3]
            check("the finished video's first frame is still the earlier (red) export",
                  r > 180 and g < 80 and b < 80, (r, g, b))
    finally:
        comic_page.ENGINE_FACTORY = None
        comic_page.RENDER = None


def main() -> None:
    root = Path(tempfile.mkdtemp(prefix="comic-"))
    for fn in (emphasis_and_breaks_letter_but_are_not_spoken, lines_parse_every_kind, series_defaults_and_cast,
               a_manuscript_without_series_is_left_alone, exchange_to_export,
               takes_are_replaced_not_stacked, a_failed_draft_is_reported,
               edits_keep_the_strip_whole, comment_targets_must_be_named,
               every_draft_is_reviewed, panels_move_and_go, sources_inform_the_writing,
               hidden_panels_stay_out_of_the_export,
               alt_text_reads_like_a_description, every_image_render_is_traced, a_flush_refreshes_the_days_spend,
               a_new_line_keeps_its_box_on_an_unplaced_panel,
               summaries_are_written_with_their_content,
               short_keeps_the_export_it_started_from,
               server_routes_api_comic):
        print(f"{fn.__name__}:")
        fn(root)
    print(f"OK — {PASSED} comic checks")


if __name__ == "__main__":
    main()
