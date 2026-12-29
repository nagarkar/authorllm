"""The strip editor's server side: `/api/comic` on the audiobook page.

Every method names the manuscript (a comic series, `comic.is_series`).
Long work (drafting takes, rendering art, answering a comment) runs on a
thread of its own as a **job**, so a request returns at once and the page
polls `jobs`; a job left by a server that is gone is simply missing, and
the page says so.

Methods:

    series {}                         -> settings, cast with picked sheets, strips
    strip {stem}                      -> the strip as the editor needs it
    newStrip {title, exchange}        -> a new strip file, attached to the series guide
    setTitle {stem, title}            -> the strip renamed (heading and strip block; number kept)
    setExchange {stem, text}          -> the exchange block rewritten
    draft {stem}                      -> job: two or three takes written into the tab
    pickTake {stem, take}             -> that take becomes the strip
    setLine {stem, panel, n, text?, kind?, speaker?}
    addLine {stem, panel, kind, speaker, text}
    deleteLine {stem, panel, n}
    moveLine {stem, panel, n, to}     -> line `n` said at place `to`; its balloon keeps its box
    setPanel {stem, panel, description}
    hidePanel {stem, panel, hidden}   -> keep a panel out of the export (dimmed in the editor)
    movePanel {stem, panel, to}       -> the strip's panels with `panel` now at `to`
    deletePanel {stem, panel}         -> {rows}: the panel's rows, for restorePanel
    restorePanel {stem, at, rows}     -> the panel back as panel `at` (undo)
    fitArt {stem, panel}              -> job: where each head and mouth is in the panel's art
    variants {stem, panel, n}         -> job: other ways to say the line
    sources                           -> {chosen, manuscripts: [{name, tabs}]}
    setSources {sources: {manuscript: [file, ...]}}
    setPost {stem, text}
    saveLayout {stem, layout}
    keyPanel {stem, panel}            -> the panel's key, minted if it has none
    render {stem, panel, note?, count?} -> job: new candidates for the panel
    pickArt {stem, panel, name}
    renderSheet {cast, note?, count?, from?} -> job: candidates for a character sheet
    pickSheet {cast, name}
    jobs {ids}                        -> each job's state
    comments {stem}                   -> threads on the strip
    comment {stem, anchor, text, thread?} -> job: the agent's answer
    commentApply {id}                 -> its proposal carried out
    commentDismiss {thread}
    check {stem, final?}              -> findings
    export {stem, images}             -> the exported PNGs written, after the final check
    publish {stem, dryRun?}           -> the site PR (or its plan)
    publishStatus {stem}              -> each publishing step checked now: GitHub, merged, site,
                                         the YouTube Short and the Community post
    voices {stem?}                    -> the characters and their voices, the sound setting,
                                         the music beds and the one this strip gets
    setSound {sound}                  -> the series' Short sound: voices+music | voices | music | silent
    setStripMusic {stem, music}       -> this strip's bed: "" (its turn), "none" or a track
    findVoices {search, library?}     -> the account's voices, or the shared library's
    setVoice {key, voiceId, voiceName, publicOwnerId?, speed?} -> write the cast.md row
    hearLine {key, text}              -> the words in that voice (a few plan characters)
    shortPreview {stem}               -> job: the Short as it would be uploaded, nothing sent
    previewNow {stem}                 -> the preview made from the strip as it is, if there is one
    voiceSample {url}                 -> ElevenLabs' free sample of a voice, served from here
    youtubeShort {stem, again?}       -> job: make the Short from the export and upload it
    communityKit {stem}               -> the Community post's images, text and link
    communityPosted {stem, posted}    -> mark the Community post as posted by hand (or not)
    stripForms {stem}                 -> {docUrl, tabUrl, formsUrl, forms: [{id, panel, n, speaker,
                                         old, new, origin, ruling}]}: the merge forms on the
                                         strip's lines, as its tab holds them (read-only)
    ruleForm {stem, id, verdict, text?} -> that form, its ruling held (accept | edit | decline;
                                         null takes it back), as the Merge forms page holds it
    mergeStrip {stem}                 -> the Merge forms page's merge of this one file

The model turns (draft, comment) go through the engines layer with the
comment engine (`para_comments.engine_choice`, default the claude
subscription). Renders go through `illus.render_slot`, so the series' pin
decides the model.

Never imports: gdocs. The three form methods reach the Doc through
`forms_page` (`forms_page.strip_method`), which owns the Merge forms page's
reading, rulings and merge.
"""

from __future__ import annotations

import base64
import json
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from datetime import date
from pathlib import Path
from typing import Any

from . import api, audio, comic, comic_voices, comic_youtube, illus
from .db import ko_fields, now_iso

ACTOR = "comic-page"
DRAFT_PROMPT = Path(__file__).resolve().parent / "prompts" / "comic-draft.md"
COMMENT_PROMPT = Path(__file__).resolve().parent / "prompts" / "comic-comment.md"
REVIEW_PROMPT = Path(__file__).resolve().parent / "prompts" / "comic-review.md"
VARIANTS_PROMPT = Path(__file__).resolve().parent / "prompts" / "comic-variants.md"
# Source tabs are the author's own writing, read by every model turn on the
# series (drafting, review, comments, variants) for phrasing and
# expressions. Capped so a long list cannot crowd out the strip itself.
SOURCES_CAP = 120_000
# The series' brief in the author's words (cast, tone, boundaries), at the
# manuscript root beside series.toml; optional. The reviewer reads it.
BRIEF_FILE = "series.md"
STEM_PREFIX = "comic:"

_JOBS: dict[str, dict] = {}
_LOCK = threading.Lock()

TAKES_SCHEMA: dict = {
    "type": "object",
    "properties": {"takes": {"type": "array", "items": {
        "type": "object",
        "properties": {
            "title": {"type": "string"}, "summary": {"type": "string"},
            "casting": {"type": "string"},
            "ending": {"type": "string"}, "postText": {"type": "string"},
            "panels": {"type": "array", "items": {
                "type": "object",
                "properties": {
                    "description": {"type": "string"},
                    "cast": {"type": "array", "items": {"type": "string"}},
                    "lines": {"type": "array", "items": {
                        "type": "object",
                        "properties": {"kind": {"type": "string", "enum": list(comic.KINDS)},
                                       "speaker": {"type": "string"},
                                       "text": {"type": "string"}},
                        "required": ["kind", "speaker", "text"],
                        "additionalProperties": False}}},
                "required": ["description", "cast", "lines"],
                "additionalProperties": False}}},
        "required": ["title", "summary", "casting", "ending", "postText", "panels"],
        "additionalProperties": False}}},
    "required": ["takes"],
    "additionalProperties": False,
}

TAKE_SCHEMA: dict = TAKES_SCHEMA["properties"]["takes"]["items"]

REVIEW_SCHEMA: dict = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "verdict": {"type": "string"},
        "findings": {"type": "array", "items": {
            "type": "object",
            "properties": {"where": {"type": "string"}, "text": {"type": "string"}},
            "required": ["where", "text"], "additionalProperties": False}},
        "recommendation": {"type": "string"},
        "options": {"type": "array", "items": {
            "type": "object",
            "properties": {"name": {"type": "string"}, "gives_up": {"type": "string"},
                           "take": TAKE_SCHEMA},
            "required": ["name", "gives_up", "take"], "additionalProperties": False}},
    },
    "required": ["summary", "verdict", "findings", "recommendation", "options"],
    "additionalProperties": False,
}

VARIANTS_SCHEMA: dict = {
    "type": "object",
    "properties": {"variants": {"type": "array", "items": {
        "type": "object",
        "properties": {"text": {"type": "string"}, "note": {"type": "string"},
                       "source": {"type": "string"}},
        "required": ["text", "note", "source"], "additionalProperties": False}}},
    "required": ["variants"],
    "additionalProperties": False,
}

COMMENT_SCHEMA: dict = {
    "type": "object",
    "properties": {
        "outcome": {"type": "string", "enum": ["answer", "line", "panel", "rerender"]},
        "text": {"type": "string"},
        "proposed": {"type": ["string", "null"]},
        "note": {"type": ["string", "null"]},
        "panel": {"type": ["integer", "null"]},
        "line": {"type": ["integer", "null"]},
    },
    "required": ["outcome", "text", "proposed", "note", "panel", "line"],
    "additionalProperties": False,
}

# Tests replace these: the engine maker and the render function.
ENGINE_FACTORY = None
RENDER = None
# Tests set this to a fake `llmlm.vision.look`.
LOOK = None


# ------------------------------------------------------------------ helpers

def _root(manuscript: dict) -> Path:
    return Path(manuscript["path"])


def _file(manuscript: dict, stem: str) -> Path:
    if not re.fullmatch(r"[\w.-]+", stem or ""):
        raise ValueError("a strip is named by its file stem")
    path = _root(manuscript) / f"{stem}.md"
    if not path.exists():
        raise LookupError(f"no strip '{stem}'")
    return path


def _prompts(manuscript: dict) -> dict:
    return illus.load_prompts(_root(manuscript))


def _data(manuscript: dict, stem: str) -> dict:
    data = comic.parse_strip(_file(manuscript, stem).read_text(encoding="utf-8"),
                             _prompts(manuscript))
    data["hidden"] = comic.hidden_keys(_root(manuscript), stem)
    return data


def _raw_url(manuscript: dict, rel: str) -> str:
    from urllib.parse import quote
    return f"/raw/{quote(manuscript['name'])}/{quote(rel)}"


def strips(manuscript: dict) -> list[dict]:
    root = _root(manuscript)
    out = []
    for p in sorted(root.glob("*.md")):
        if p.name in (comic.CAST_FILE,) or p.name.startswith("_"):
            continue
        text = p.read_text(encoding="utf-8")
        if "## Exchange" not in text and "[Strip:" not in text:
            continue
        d = comic.parse_strip(text)
        state = ("picked" if d["panels"] else "takes" if d["takes"]
                 else "exchange")
        exported = (root / illus.ILLUS_DIR / f"{p.stem}-export-row.png").exists()
        out.append({"stem": p.stem, "title": d["title"], "state": state,
                    "panels": len(d["panels"]), "takes": len(d["takes"]),
                    "exported": exported})
    return out


def _cast(manuscript: dict) -> list[dict]:
    root = _root(manuscript)
    text = (root / comic.CAST_FILE).read_text(encoding="utf-8") if (root / comic.CAST_FILE).exists() else ""
    slots = illus.scan_text(text, illus.load_prompts(root))
    out = []
    for s in slots:
        if not s.get("cast_id"):
            continue
        embed = illus.embed_target(text, s["key"]) if s.get("key") else None
        cands = illus.slot_candidates(root, s["key"]) if s.get("key") else []
        out.append({"id": s["cast_id"], "key": s.get("key"),
                    "description": s["prompt"],
                    "picked": embed, "pickedUrl": _raw_url(manuscript, f"{illus.ILLUS_DIR}/{embed}") if embed else None,
                    "candidates": [{"name": c["name"], "n": c["n"],
                                    "url": _raw_url(manuscript, f"{illus.ILLUS_DIR}/{c['name']}")}
                                   for c in cands]})
    return out


def strip_model(manuscript: dict, stem: str) -> dict:
    root = _root(manuscript)
    data = _data(manuscript, stem)
    series = comic.load_series(root)
    panels = []
    for p in data["panels"]:
        cands = illus.slot_candidates(root, p.key) if p.key else []
        panels.append({
            "index": p.index, "key": p.key, "description": p.slot.get("prompt", ""),
            "cast": p.slot.get("cast") or [],
            "hidden": bool(p.key and p.key in data["hidden"]),
            "art": p.embed, "artUrl": _raw_url(manuscript, p.embed) if p.embed else None,
            "candidates": [{"name": c["name"], "n": c["n"],
                            "url": _raw_url(manuscript, f"{illus.ILLUS_DIR}/{c['name']}")}
                           for c in cands],
            "lines": [ln.as_dict() for ln in p.lines]})
    exports = {}
    for kind in ("row", "stack"):
        f = root / illus.ILLUS_DIR / f"{stem}-export-{kind}.png"
        if f.exists():
            exports[kind] = _raw_url(manuscript, f"{illus.ILLUS_DIR}/{f.name}")
    return {"stem": stem, "title": data["title"],
            "stripTitle": (data["strip"] or {}).get("title", ""),
            "number": (data["strip"] or {}).get("number", ""),
            "exchange": data["exchange"]["body"] if data["exchange"] else "",
            "takes": [{k: t[k] for k in ("name", "summary", "inUse", "casting", "ending",
                                         "postText", "note", "panels")}
                      for t in data["takes"]],
            "post": data["post"]["body"] if data["post"] else "",
            "review": data["review"]["body"] if data["review"] else "",
            "panels": panels,
            "layout": comic.load_layout(root, stem),
            "series": series, "castIds": comic.cast_ids(root),
            "checks": comic.check_strip(root, data, series),
            "exports": exports, "exportsStale": exports_stale(root, stem)}


def _attach(db, manuscript: dict, file: str) -> None:
    from . import styles
    guide = styles.root_guide(db, manuscript["id"])
    if guide:
        styles.attach_file(db, manuscript["id"], file, guide)


def new_strip(db, manuscript: dict, title: str, exchange: str) -> dict:
    root = _root(manuscript)
    title = " ".join(str(title).split()) or "Untitled"
    numbers = [int(m.group(1)) for p in root.glob("*.md")
               if (m := re.match(r"(\d{3})-", p.name))]
    number = max(numbers, default=0) + 1
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:40] or "strip"
    stem = f"{number:03d}-{slug}"
    path = root / f"{stem}.md"
    path.write_text(comic.new_strip_text(title, number, exchange.strip()), encoding="utf-8")
    _attach(db, manuscript, path.name)
    return {"stem": stem, "number": number}


def set_exchange(manuscript: dict, stem: str, text: str) -> dict:
    path = _file(manuscript, stem)
    raw = path.read_text(encoding="utf-8")
    data = comic.parse_strip(raw)
    rows = raw.split("\n")
    block = comic.omit_block("Exchange", text)
    if data["exchange"]:
        rows[data["exchange"]["start"] - 1:data["exchange"]["end"]] = block
    else:
        rows[2:2] = [*block, ""]
    path.write_text("\n".join(rows), encoding="utf-8")
    return {"ok": True}


# ------------------------------------------------------------------ jobs

def _job(kind: str, fn, *, inline: bool = False, progress: dict | None = None,
         detail: dict | None = None, manuscript: dict | None = None,
         workspace: str | None = None) -> dict:
    """Run `fn` as a page job. `progress` is a dict the work updates as it
    goes ({done, of, written} for a render), read by `jobs` so the page can
    show each image as it lands. Every job leaves one trace line (surface
    "page", verb "comic.<kind>", its duration and `detail`) and writes the
    usage it spent: this server is long-lived, so otherwise its spend
    waited for the process to exit."""
    jid = uuid.uuid4().hex[:10]
    job = {"id": jid, "kind": kind, "state": "running", "started": now_iso(),
           "result": None, "error": ""}
    if progress is not None:
        job["progress"] = progress
    with _LOCK:
        _JOBS[jid] = job
        _RUNNING[0] += 1

    def run() -> None:
        t0 = time.monotonic()
        try:
            job["result"] = fn()
            job["state"] = "done"
        except BaseException as err:  # noqa: BLE001 — every failure is reported
            job["state"] = "failed"
            job["error"] = str(err) or type(err).__name__
        job["finished"] = now_iso()
        _trace_job(kind, job, int((time.monotonic() - t0) * 1000), detail,
                   manuscript, workspace)

    if inline:
        run()
    else:
        threading.Thread(target=run, name=f"comic-{kind}-{jid}", daemon=True).start()
    return _copy(job)


_RUNNING = [0]  # comic jobs under way in this process


def _trace_job(kind, job, duration_ms, detail, manuscript, workspace) -> None:
    from . import tracelog, usage

    try:
        tracelog.record(f"comic.{kind}", surface="page", workspace=workspace,
                        manuscript=(manuscript or {}).get("name"),
                        duration_ms=duration_ms, ok=job["state"] == "done",
                        error=job["error"] or None, detail=detail)
    except Exception:  # noqa: BLE001 — a trace must not break the job it measures
        pass
    # The usage recorder is one per process, so its spend is written only
    # once no comic job is left running: a job that finished first would
    # otherwise write another's spend under its own label, or swap the
    # recorder out from under a call still recording.
    with _LOCK:
        _RUNNING[0] -= 1
        last = _RUNNING[0] == 0
    if last:
        try:
            usage.flush("page comic")
        except Exception:  # noqa: BLE001
            pass


def _copy(job: dict) -> dict:
    out = dict(job)
    if "progress" in out:
        out["progress"] = {k: (list(v) if isinstance(v, list) else v)
                           for k, v in out["progress"].items()}
    return out


def jobs(ids: list[str]) -> dict:
    with _LOCK:
        return {i: (_copy(_JOBS[i]) if i in _JOBS else {"id": i, "state": "missing",
                    "error": "the server restarted while this ran; start it again"})
                for i in ids}


def engine_choice(manuscript: dict) -> tuple[str, str]:
    """(engine, model) for the series' model turns: series.toml `[engine]`
    `name` and `model` when set, else the comment engine
    (`para_comments.engine_choice`, the global config)."""
    from . import para_comments
    own = comic.load_series(_root(manuscript)).get("engine") or {}
    name, model = para_comments.engine_choice()
    return (str(own.get("name") or name), str(own.get("model") or (model if not own.get("name") else "")))


def review_engine_choice(manuscript: dict) -> tuple[str, str]:
    """(engine, model) for the independent review: series.toml `[review]`
    `name` and `model` when set, else the drafting engine. Its independence
    comes from a fresh context that never saw the draft being written; a
    different engine or model there makes it more independent still."""
    own = comic.load_series(_root(manuscript)).get("review") or {}
    name, model = engine_choice(manuscript)
    return (str(own.get("name") or name), str(own.get("model") or (model if not own.get("name") else "")))


def _engine(manuscript: dict, role: str = "draft"):
    if ENGINE_FACTORY:
        return ENGINE_FACTORY()
    from . import para_comments
    choice = review_engine_choice(manuscript) if role == "review" else engine_choice(manuscript)
    return para_comments._make_engine(*choice)


def _standing(db, manuscript: dict, file: str) -> list[str]:
    from .styles import effective_style
    root = _root(manuscript)
    laws = effective_style(db, manuscript["id"], file)
    law_text = "\n".join(f"- ({e['aspect']}) {e['statement']}" for e in laws
                         if e["aspect"] in ("tone", "structure", "illustration"))
    cast = "\n".join(f"- {c['id']}: {c['description']}" for c in _cast(manuscript))
    series = comic.load_series(root)
    out = [f"THE SERIES' STYLE LAWS (ratified by the author; they bind you):\n{law_text}",
           f"THE CAST (ids and what each looks like):\n{cast}",
           "SERIES SETTINGS:\n" + json.dumps(series, ensure_ascii=False, indent=1)]
    sources = source_text(db, series)
    if sources:
        out.append("SOURCE TEXTS (the author's own writing, chosen for this series: draw on "
                   "their phrasing, images and expressions to say things the author's way; "
                   "adapt rather than paste, and keep lines short enough for a balloon):\n"
                   + sources)
    return out


# ------------------------------------------------------------------ sources

def _tab_title(text: str, file: str) -> str:
    for row in text.split("\n")[:40]:
        m = re.match(r"^#\s+(.+)$", row)
        if m:
            return m.group(1).replace("**", "").strip()
    return file[:-3]


def _tabs(manuscript: dict) -> list[dict]:
    from .revisions import iter_manuscript_paths
    try:
        paths = iter_manuscript_paths(Path(manuscript["path"]))
    except OSError:
        return []
    out = []
    for rel, f in sorted(paths.items()):
        if not rel.endswith(".md") or "/" in rel:
            continue
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        out.append({"file": rel, "title": _tab_title(text, rel), "words": len(text.split())})
    return out


def sources(db, manuscript: dict) -> dict:
    """The tabs chosen as sources, and every manuscript's tabs to choose from."""
    chosen = comic.load_series(_root(manuscript)).get("sources") or {}
    rows = db.all("SELECT * FROM manuscripts ORDER BY name")
    return {"chosen": chosen,
            "manuscripts": [{"name": r["name"], "tabs": _tabs(dict(r))} for r in rows
                            if r["name"] != manuscript["name"]]}


def set_sources(db, manuscript: dict, chosen: dict) -> dict:
    clean: dict[str, list[str]] = {}
    saved = comic.load_series(_root(manuscript)).get("sources") or {}
    for name, files in (chosen or {}).items():
        files = [str(f) for f in files or [] if str(f).strip()]
        if not files:
            continue
        try:
            api.get_manuscript(db, str(name))
        except LookupError:
            if str(name) in saved:
                continue          # a manuscript since removed: drop it, keep the rest
            raise
        clean[str(name)] = sorted(set(files))
    comic.set_sources(_root(manuscript), clean)
    return {"chosen": clean}


def source_text(db, series: dict) -> str:
    """The chosen tabs' text, each headed by its manuscript and title,
    cut off at SOURCES_CAP with a note saying what was left out."""
    parts, total, left_out = [], 0, []
    for name, files in (series.get("sources") or {}).items():
        try:
            root = Path(api.get_manuscript(db, name)["path"])
        except LookupError:
            left_out.append(f"{name} (no such manuscript)")
            continue
        for file in files:
            f = root / file
            if not f.exists():
                left_out.append(f"{name}/{file} (missing)")
                continue
            text = f.read_text(encoding="utf-8", errors="replace").strip()
            if total + len(text) > SOURCES_CAP:
                left_out.append(f"{name}/{file} (over the length cap)")
                continue
            total += len(text)
            parts.append(f"=== {name}: {_tab_title(text, file)} ({file}) ===\n{text}")
    if left_out:
        parts.append("(left out: " + "; ".join(left_out) + ")")
    return "\n\n".join(parts)


def variants(db, manuscript: dict, stem: str, panel: int, n: int, workspace: str | None,
             inline: bool = False) -> dict:
    """Other ways to say one line, drawn from the source texts and the
    series' voice. Nothing changes until the author uses one."""
    path = _file(manuscript, stem)
    data = _data(manuscript, stem)
    p = comic._panel(data, panel)
    ln = comic._line(p, n)
    standing = _standing(db, manuscript, path.name)
    script = comic.strip_script(data)
    said = comic.format_line(ln.kind, ln.speaker, ln.text)

    def work():
        reply = _engine(manuscript).send(
            {"standing": standing, "manuscript": manuscript["name"], "essay": path.name,
             "workspace": workspace, "protocol": VARIANTS_PROMPT.read_text(encoding="utf-8"),
             "reply_schema": VARIANTS_SCHEMA},
            f"THE STRIP:\n{script}\n\nTHE LINE (panel {panel + 1}, line {n + 1}):\n{said}\n\n"
            "Give other ways to say it.")
        out = [{"text": " ".join(str(v.get("text", "")).split()),
                "note": " ".join(str(v.get("note", "")).split()),
                "source": " ".join(str(v.get("source", "")).split())}
               for v in reply.get("variants") or [] if str(v.get("text", "")).strip()]
        return {"panel": panel, "n": n, "line": ln.text, "variants": out}
    return _job("variants", work, inline=inline, detail={"stem": stem, "panel": panel + 1, "n": n},
                manuscript=manuscript, workspace=workspace)


FIGURES_SCHEMA: dict = {
    "type": "object",
    "properties": {"figures": {"type": "array", "items": {
        "type": "object",
        "properties": {"name": {"type": "string"},
                       "head_x": {"type": "number"}, "head_y": {"type": "number"},
                       "mouth_x": {"type": "number"}, "mouth_y": {"type": "number"}},
        "required": ["name", "head_x", "head_y", "mouth_x", "mouth_y"],
        "additionalProperties": False}}},
    "required": ["figures"],
    "additionalProperties": False,
}


def fit_art(manuscript: dict, stem: str, panel: int, workspace: str | None,
            inline: bool = False) -> dict:
    """Where each cast member's head and mouth are in a panel's picked art,
    as fractions of the picture, by a look at the picture (`llmlm.vision`,
    on the Codex plan). The page places the balloons from them ("Fit to
    art", comicDraw.ts placeBySpeakers) and saves them with an undo; this
    changes nothing on disk."""
    data = _data(manuscript, stem)
    p = comic._panel(data, panel)
    if not p.embed:
        raise ValueError(f"panel {panel + 1} has no picked art to fit the balloons to")
    art = (_root(manuscript) / p.embed).read_bytes()
    looks = {c["id"]: c.get("description", "") for c in _cast(manuscript)}
    cast = p.slot.get("cast") or []
    who = "\n".join(f"- {c}: {' '.join(str(looks.get(c, '')).split())[:300]}" for c in cast)
    question = ("This is one comic panel. The characters who may be in it, by id and look:\n"
                f"{who}\n\nFor each one you can see, give the top of the head and the mouth "
                "as fractions of the picture: x from 0 at the left edge to 1 at the right, y "
                "from 0 at the top to 1 at the bottom. Use the ids above as names; leave out "
                "anyone not in the picture.")

    def work():
        look = LOOK
        if look is None:
            from llmlm.vision import look
        reply = look(question, [art], FIGURES_SCHEMA)
        clamp = lambda v: max(0.0, min(1.0, float(v)))  # noqa: E731
        figures = [{"name": str(f.get("name", "")).strip().lower(),
                    **{k: clamp(f.get(k, 0)) for k in ("head_x", "head_y", "mouth_x", "mouth_y")}}
                   for f in reply.get("figures") or [] if str(f.get("name", "")).strip()]
        return {"panel": panel, "figures": figures}
    return _job("fit", work, inline=inline, detail={"stem": stem, "panel": panel + 1},
                manuscript=manuscript, workspace=workspace)


# ------------------------------------------------------- panel order and comments

# One panel reorder at a time: each reads the strip, rewrites it and then
# re-points the comments, and two interleaved would mix their mappings.
_PANEL_LOCK = threading.Lock()


def key_panels(manuscript: dict, stem: str) -> None:
    """Give every panel its key (its prompt file), so its art, balloons and
    comments can follow it when panels move; panels are keyed when a take
    is picked, and again before any move, for strips picked earlier."""
    root = _root(manuscript)
    for i in range(len(_data(manuscript, stem)["panels"])):
        illus.ensure_key(root, _panel_slot(manuscript, stem, i))


def _remap_comments(db, manuscript: dict, stem: str, mapping: dict[int, int | None],
                    keys: dict[int, str | None], restore: tuple[str, int] | None = None) -> None:
    """Keep each comment on its panel when panels move. A deleted panel's
    comments are parked as `removed:<key>|<anchor>` (hidden) and come back
    with the panel on undo (`restore` = (key, its new index))."""
    for r in _comment_rows(db, manuscript, stem):
        anchor = r["section_id"] or ""
        if anchor.startswith("removed:"):
            if restore and anchor.startswith(f"removed:{restore[0]}|"):
                parts = anchor.split("|", 1)[1].split(":")
                old = int(parts[1])
                parts[1] = str(restore[1])
                detail = json.loads(r.get("detail") or "{}")
                reply = detail.get("reply") or {}
                changes = {"section_id": ":".join(parts)}
                if str(reply.get("panel") or "").isdigit():
                    reply["panel"] = int(reply["panel"]) - old + restore[1]
                    changes["detail"] = json.dumps(detail, ensure_ascii=False)
                db.update("paragraph_comments", r["id"], changes)
            continue
        parts = anchor.split(":")
        if parts[0] not in ("panel", "line", "area") or len(parts) < 2 or not parts[1].isdigit():
            continue
        old = int(parts[1])
        if old not in mapping:
            continue
        new = mapping[old]
        detail = json.loads(r.get("detail") or "{}")
        reply = detail.get("reply") or {}
        if new is not None and new != old and str(reply.get("panel") or "").isdigit():
            # A waiting proposal names its panel by number (from 1): keep it on the same panel.
            reply["panel"] = int(reply["panel"]) - old + new
            db.update("paragraph_comments", r["id"], {"detail": json.dumps(detail, ensure_ascii=False)})
        if new is None:
            db.update("paragraph_comments", r["id"], {"section_id": f"removed:{keys.get(old)}|{anchor}"})
        elif new != old:
            parts[1] = str(new)
            db.update("paragraph_comments", r["id"], {"section_id": ":".join(parts)})


def move_panel(db, manuscript: dict, stem: str, panel: int, to: int) -> dict:
    with _PANEL_LOCK:
        return _move_panel(db, manuscript, stem, panel, to)


def _move_panel(db, manuscript: dict, stem: str, panel: int, to: int) -> dict:
    path = _file(manuscript, stem)
    key_panels(manuscript, stem)
    count = len(_data(manuscript, stem)["panels"])
    if not (0 <= panel < count and 0 <= to < count):
        raise ValueError(f"the strip has panels 1 to {count}")
    order = list(range(count))
    order.insert(to, order.pop(panel))
    comic.reorder_panels(path, order)
    _remap_comments(db, manuscript, stem, {old: new for new, old in enumerate(order)}, {})
    return {"order": order}


def delete_panel(db, manuscript: dict, stem: str, panel: int) -> dict:
    with _PANEL_LOCK:
        return _delete_panel(db, manuscript, stem, panel)


def _delete_panel(db, manuscript: dict, stem: str, panel: int) -> dict:
    path = _file(manuscript, stem)
    key_panels(manuscript, stem)
    data = _data(manuscript, stem)
    count = len(data["panels"])
    keys = {p.index: p.key for p in data["panels"]}
    rows = comic.delete_panel(path, panel)
    mapping: dict[int, int | None] = {i: (None if i == panel else i - (i > panel)) for i in range(count)}
    _remap_comments(db, manuscript, stem, mapping, keys)
    return {"rows": rows, "key": keys.get(panel)}


def restore_panel(db, manuscript: dict, stem: str, at: int, rows: list) -> dict:
    with _PANEL_LOCK:
        return _restore_panel(db, manuscript, stem, at, rows)


def _restore_panel(db, manuscript: dict, stem: str, at: int, rows: list) -> dict:
    path = _file(manuscript, stem)
    count = len(_data(manuscript, stem)["panels"])
    comic.insert_panel(path, at, rows)
    key = illus.slot_key(illus.parse_tag(str(rows[0])) or {})
    _remap_comments(db, manuscript, stem, {i: i + (i >= at) for i in range(count)}, {},
                    restore=(key, at) if key else None)
    return {"at": at}


def _brief(manuscript: dict) -> str:
    f = _root(manuscript) / BRIEF_FILE
    return f.read_text(encoding="utf-8").strip() if f.exists() else ""


def review_text(reply: dict, added: list, failed: str = "") -> str:
    """The `## Review` block: verdict, findings, recommendation, and the
    takes the rewrites became."""
    def one(v: object) -> str:   # one line; a quote the model escaped reads as a quote
        return " ".join(str(v or "").replace('\\"', '"').split())

    rows = [f"summary: {one(reply.get('summary'))}"] if reply.get("summary") else []
    rows += [f"verdict: {one(reply.get('verdict'))}", ""]
    rows += [f"- {one(f.get('where'))}: {one(f.get('text'))}" for f in reply.get("findings") or []]
    rows += ["", f"recommendation: {one(reply.get('recommendation'))}"]
    for name, opt in added:
        rows.append(f"option: {name} (gives up: {one(opt.get('gives_up'))})")
    if failed:
        rows.append(f"note: {one(failed)}")
    return "\n".join(rows)


def _review_standing(db, manuscript: dict, path: Path) -> list[str]:
    """What the reviewer reads first; gathered on the caller's thread (the
    database connection stays there)."""
    standing = _standing(db, manuscript, path.name)
    brief = _brief(manuscript)
    return ([f"THE SERIES BRIEF (the author's decisions, in their words):\n{brief}", *standing]
            if brief else standing)


REWRITE_LABEL = "review"


def _is_rewrite(take: dict) -> bool:
    return f"· {REWRITE_LABEL}" in take["name"]


def _review_work(standing: list[str], manuscript: dict, path: Path, workspace: str | None,
                 target: str = "") -> dict:
    """One independent review: of the drafted takes (`target` "takes"), or
    of the picked strip ("strip"); by default the strip once there is one.
    Rewrites from an earlier review are replaced, never stacked or read as
    drafted takes. The verdict is written first, so a rewrite that cannot be
    saved never loses it; and nothing is written if the file changed while
    the model read it."""
    raw = path.read_text(encoding="utf-8")
    data = comic.parse_strip(raw, _prompts(manuscript))
    data["hidden"] = comic.hidden_keys(_root(manuscript), path.stem)
    drafted = [t for t in data["takes"] if not _is_rewrite(t)]
    target = target or ("strip" if data["panels"] else "takes")
    if target == "takes" and drafted:
        script = "\n\n".join(f"{t['name'].upper()}\n{t['body']}" for t in drafted)
    elif target == "strip" and data["panels"]:
        script = "THE PICKED STRIP\n" + comic.strip_script(data)
        if data["post"]:
            script += "\n\nPOST TEXT\n" + data["post"]["body"]
    else:
        raise ValueError("there is nothing to review yet: draft takes first")
    exchange = data["exchange"]["body"] if data["exchange"] else "(none)"
    reply = _engine(manuscript, "review").send(
        {"standing": standing, "manuscript": manuscript["name"], "essay": path.name,
         "workspace": workspace, "protocol": REVIEW_PROMPT.read_text(encoding="utf-8"),
         "reply_schema": REVIEW_SCHEMA},
        "THE EXCHANGE (anonymised):\n" + exchange + "\n\n" + script
        + f"\n\nReview the {target}.")
    if path.read_text(encoding="utf-8") != raw:
        raise RuntimeError("the strip changed while it was being reviewed; review it again")
    options = [o for o in reply.get("options") or [] if (o.get("take") or {}).get("panels")]
    # The take the strip came from stays, so the takes still say which one is in use.
    comic.drop_takes(path, lambda t: _is_rewrite(t) and not t.get("inUse"))
    comic.set_review(path, review_text(reply, []))
    try:
        added = comic.append_takes(path, [{**o["take"], "note": o.get("gives_up", "")}
                                          for o in options], REWRITE_LABEL) if options else []
        failed = ""
    except Exception as e:  # noqa: BLE001 - the verdict stays; the reason is shown
        added, failed = [], f"its rewrites could not be saved: {e}"
    comic.set_review(path, review_text(reply, list(zip(added, options)), failed))
    return {"target": target, "options": len(added)}


def review(db, manuscript: dict, stem: str, workspace: str | None, inline: bool = False,
           target: str = "") -> dict:
    if target not in ("", "takes", "strip"):
        raise ValueError("review the takes or the strip")
    path = _file(manuscript, stem)
    standing = _review_standing(db, manuscript, path)
    return _job("review", lambda: _review_work(standing, manuscript, path, workspace, target),
                inline=inline, detail={"stem": stem, "target": target},
                manuscript=manuscript, workspace=workspace)


def draft(db, manuscript: dict, stem: str, workspace: str | None, inline: bool = False) -> dict:
    path = _file(manuscript, stem)
    data = comic.parse_strip(path.read_text(encoding="utf-8"))
    if not data["exchange"] or not data["exchange"]["body"].strip():
        raise ValueError("the strip has no exchange to draft from")
    standing = _standing(db, manuscript, path.name)
    review_standing = _review_standing(db, manuscript, path)

    def work():
        engine = _engine(manuscript)
        reply = engine.send({"standing": standing, "manuscript": manuscript["name"],
                             "essay": path.name, "workspace": workspace,
                             "protocol": DRAFT_PROMPT.read_text(encoding="utf-8"),
                             "reply_schema": TAKES_SCHEMA},
                            "THE EXCHANGE (anonymised):\n" + data["exchange"]["body"]
                            + "\n\nWrite two or three takes.")
        takes = reply.get("takes") or []
        if not takes:
            raise RuntimeError("the draft came back with no takes")
        comic.write_takes(path, takes)
        # The review is part of every draft. A review that fails leaves the
        # takes in place and says why; Review again retries it.
        try:
            reviewed = _review_work(review_standing, manuscript, path, workspace, "takes")
        except Exception as e:  # noqa: BLE001 - reported on the job, never lost
            return {"takes": len(takes), "review": f"the review failed: {e}"}
        return {"takes": len(takes), "review": "done", "options": reviewed["options"]}
    return _job("draft", work, inline=inline, detail={"stem": stem},
                manuscript=manuscript, workspace=workspace)


def _panel_slot(manuscript: dict, stem: str, panel: int) -> dict:
    """The panel's slot as illus scans it (key, description hash, cast),
    so a render is exactly what `illus render` would do."""
    data = _data(manuscript, stem)
    p = comic._panel(data, panel)
    path = _file(manuscript, stem)
    slots = illus.scan_text(path.read_text(encoding="utf-8"), _prompts(manuscript))
    slot = next((x for x in slots if x["line"] == p.tag_line), None)
    if slot is None:
        raise LookupError(f"panel {panel + 1} is not an illustration slot")
    return {**slot, "file": path.name}


def _render(db, manuscript, slot, config, count, note, from_n=None, progress=None):
    def landed(name: str) -> None:
        if progress is not None:
            with _LOCK:
                progress["done"] += 1
                progress["written"].append(name)

    if RENDER:
        return RENDER(db, manuscript, slot, config, count=count, note=note, from_n=from_n,
                      on_written=landed)
    return illus.render_slot(db, manuscript, slot, config, count=count, note=note,
                             from_n=from_n, on_written=landed)


def staging(cast: list[str]) -> str:
    """Where the figures stand, from the panel's cast list, which the draft
    writes from left to right (prompts/comic-draft.md). The page places each
    balloon above its speaker by the same order (comicDraw.ts autoPlace), so
    an unmoved balloon starts over the right head."""
    if len(cast) < 2:
        return ""
    return "From left to right in the picture: " + ", ".join(f"the {c}" for c in cast) + "."


def render(db_factory, manuscript: dict, stem: str, panel: int, note: str,
           count: int, workspace: str | None, inline: bool = False) -> dict:
    slot = _panel_slot(manuscript, stem, panel)
    progress = {"done": 0, "of": count, "written": []}
    note = " ".join(filter(None, [staging(slot.get("cast") or []), (note or "").strip()]))

    def work():
        db = db_factory()
        config = api.load_config(workspace)
        out = _render(db, manuscript, slot, config, count, note, progress=progress)
        return {"written": out.get("written"), "model": out.get("model")}
    return _job("render", work, inline=inline, progress=progress,
                detail={"stem": stem, "panel": panel + 1, "key": slot.get("key"),
                        "count": count, "note": bool(note and note.strip())},
                manuscript=manuscript, workspace=workspace)


def render_sheet(db_factory, manuscript: dict, cast_id: str, note: str, count: int,
                 source: str | None, workspace: str | None, inline: bool = False) -> dict:
    root = _root(manuscript)
    text = (root / comic.CAST_FILE).read_text(encoding="utf-8")
    slot = next((s for s in illus.scan_text(text, illus.load_prompts(root))
                 if s.get("cast_id") == cast_id), None)
    if slot is None:
        raise LookupError(f"no character '{cast_id}' in {comic.CAST_FILE}")
    slot = {**slot, "file": comic.CAST_FILE}
    progress = {"done": 0, "of": count, "written": []}

    def work():
        db = db_factory()
        config = api.load_config(workspace)
        from_n = None
        s = slot
        if source:
            imported = illus.import_image(db, manuscript, s, Path(source))
            s = illus.relocate_slot(root, {**s, "key": imported["key"], "ref": imported["ref"]})
            from_n = int(re.sub(r"\D", "", str(imported["n"])) or 1)
        out = _render(db, manuscript, s, config, count, note, from_n=from_n,
                      progress=progress)
        return {"written": out.get("written"), "model": out.get("model")}
    return _job("sheet", work, inline=inline, progress=progress,
                detail={"cast": cast_id, "count": count, "from_file": bool(source)},
                manuscript=manuscript, workspace=workspace)


def pick_art(manuscript: dict, file: str, key: str, name: str) -> dict:
    root = _root(manuscript)
    if not (root / illus.ILLUS_DIR / name).exists():
        raise LookupError(f"no candidate {name}")
    if not name.startswith(key):
        raise ValueError("that candidate belongs to another slot")
    illus.set_embed(root / file, key, name)
    return {"picked": name}


# ------------------------------------------------------------------ comments

def _comment_rows(db, manuscript: dict, stem: str) -> list[dict]:
    return [dict(r) for r in db.all(
        "SELECT * FROM paragraph_comments WHERE manuscript_id = ? AND stem = ? "
        "ORDER BY started_at", (manuscript["id"], STEM_PREFIX + stem))]


def comments(db, manuscript: dict, stem: str) -> list[dict]:
    threads: dict[str, dict] = {}
    for r in _comment_rows(db, manuscript, stem):
        if (r["section_id"] or "").startswith("removed:"):
            continue                      # its panel was deleted; undo brings it back
        detail = json.loads(r["detail"] or "{}")
        t = threads.setdefault(r["thread_id"], {"thread": r["thread_id"],
                                                "anchor": r["section_id"],
                                                "dismissed": False, "items": []})
        if r.get("dismissed_at"):
            t["dismissed"] = True
        t["items"].append({"id": r["id"], "comment": r["comment"], "state": r["state"],
                           "outcome": r["outcome"], "answer": r["answer"],
                           "error": r["error"], "proposal": detail.get("reply"),
                           "applied": detail.get("applied")})
    return list(threads.values())


def _anchor_text(manuscript: dict, stem: str, anchor: str) -> str:
    """What the anchor points at, in words: `panel:<i>`, `line:<i>:<n>`,
    `area:<i>:x,y,w,h` (i and n from 0)."""
    data = _data(manuscript, stem)
    parts = anchor.split(":")
    if parts[0] not in ("panel", "line", "area") or len(parts) < 2:
        raise ValueError("an anchor is panel:<i>, line:<i>:<n> or area:<i>:x,y,w,h")
    p = data["panels"][int(parts[1])]
    if parts[0] == "line":
        ln = p.lines[int(parts[2])]
        return f"panel {p.index + 1}, line {ln.n + 1}: {comic.format_line(ln.kind, ln.speaker, ln.text)}"
    if parts[0] == "area":
        return (f"panel {p.index + 1}, the area at (x, y, w, h) = {parts[2]} "
                f"(fractions of the panel); the panel shows: {p.slot.get('prompt', '')}")
    return f"panel {p.index + 1}: {p.slot.get('prompt', '')}"


def post_comment(db_factory, db, manuscript: dict, stem: str, anchor: str, text: str,
                 thread: str | None, workspace: str | None, inline: bool = False) -> dict:
    path = _file(manuscript, stem)
    text = str(text or "").strip()
    if not text:
        raise ValueError("a comment needs words")
    what = _anchor_text(manuscript, stem, anchor)
    engine_name, model = engine_choice(manuscript)
    base = ko_fields("pc")
    cid = base["id"]
    db.insert("paragraph_comments", {
        **base, "manuscript_id": manuscript["id"], "file": path.name,
        "stem": STEM_PREFIX + stem, "thread_id": thread or cid, "section_id": anchor,
        "paragraph_text": what, "comment": text, "state": "running",
        "engine": engine_name, "model": model, "started_at": now_iso()})
    standing = _standing(db, manuscript, path.name)
    earlier = [r for r in _comment_rows(db, manuscript, stem)
               if r["thread_id"] == (thread or cid) and r["id"] != cid and r["state"] == "done"]

    def work():
        wdb = db_factory()
        try:
            engine = _engine(manuscript)
            history = "".join(f"\nEarlier: {r['comment']}\nAnswer: {r['answer']}\n" for r in earlier)
            reply = engine.send({"standing": standing, "manuscript": manuscript["name"],
                                 "essay": path.name, "workspace": workspace,
                                 "protocol": COMMENT_PROMPT.read_text(encoding="utf-8"),
                                 "reply_schema": COMMENT_SCHEMA},
                                f"THE STRIP FILE:\n{path.read_text(encoding='utf-8')}\n\n"
                                f"ANCHOR: {what}{history}\nHIS COMMENT: {text}")
            wdb.update("paragraph_comments", cid, {
                "state": "done", "outcome": reply.get("outcome", "answer"),
                "answer": reply.get("text", ""),
                "detail": json.dumps({"reply": reply}, ensure_ascii=False),
                "finished_at": now_iso()})
            return {"comment": cid}
        except BaseException as err:  # noqa: BLE001
            wdb.update("paragraph_comments", cid, {"state": "failed", "error": str(err),
                                                    "finished_at": now_iso()})
            raise
    job = _job("comment", work, inline=inline, detail={"stem": stem, "anchor": anchor},
               manuscript=manuscript, workspace=workspace)
    return {**job, "comment": cid}


def apply_comment(db_factory, db, manuscript: dict, cid: str, workspace: str | None,
                  inline: bool = False) -> dict:
    row = db.one("SELECT * FROM paragraph_comments WHERE id = ? AND manuscript_id = ?",
                 (cid, manuscript["id"]))
    if row is None:
        raise LookupError("no such comment on this series")
    row = dict(row)
    detail = json.loads(row["detail"] or "{}")
    reply = detail.get("reply") or {}
    stem = row["stem"][len(STEM_PREFIX):]
    path = _file(manuscript, stem)
    outcome = reply.get("outcome")
    if outcome in ("line", "panel", "rerender") and not reply.get("panel"):
        raise ValueError("the answer does not say which panel it means; ask again")
    if outcome == "line" and not reply.get("line"):
        raise ValueError("the answer does not say which line it means; ask again")
    panel = int(reply.get("panel") or 0) - 1
    result: dict[str, Any]
    if outcome == "line":
        n = int(reply["line"]) - 1
        result = comic.set_line(path, panel, n, text=reply.get("proposed") or "",
                                prompts=_prompts(manuscript))
    elif outcome == "panel":
        result = comic.set_panel_description(path, panel, reply.get("proposed") or "",
                                             _root(manuscript), _prompts(manuscript))
    elif outcome == "rerender":
        result = render(db_factory, manuscript, stem, panel, reply.get("note") or "", 2,
                        workspace, inline=inline)
    else:
        raise ValueError("this answer proposes no change")
    detail["applied"] = {"at": now_iso(), "outcome": outcome}
    db.update("paragraph_comments", cid, {"detail": json.dumps(detail, ensure_ascii=False)})
    return {"applied": outcome, "result": result}


def dismiss_comment(db, manuscript: dict, thread: str) -> dict:
    at = now_iso()
    for r in db.all("SELECT id FROM paragraph_comments WHERE thread_id = ? AND manuscript_id = ?",
                    (thread, manuscript["id"])):
        db.update("paragraph_comments", r["id"], {"dismissed_at": at})
    return {"dismissed": thread}


# ------------------------------------------------------------------ export

def _png(data_url: str) -> bytes:
    if not isinstance(data_url, str) or not data_url.startswith("data:image/png;base64,"):
        raise ValueError("export images arrive as PNG data URLs")
    blob = base64.b64decode(data_url.split(",", 1)[1])
    if not blob.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("not a PNG")
    return blob


def export(manuscript: dict, stem: str, images: dict) -> dict:
    """Write the editor's flattened strip: row, stack and one image per
    panel, each marked with its kind inside the file. The final check runs
    first: a `stop` finding writes nothing."""
    root = _root(manuscript)
    data = _data(manuscript, stem)
    series = comic.load_series(root)
    findings = comic.check_strip(root, data, series, final=True)
    stops = [f for f in findings if f["level"] == "stop"]
    if stops:
        return {"written": [], "stopped": stops, "findings": findings}
    out = []
    directory = root / illus.ILLUS_DIR
    alt = comic.alt_text(data)
    items = [("row", images.get("row")), ("stack", images.get("stack"))]
    items += [(f"panel-{i + 1}", b) for i, b in enumerate(images.get("panels") or [])]
    # The YouTube Short's tall frames and the Community post's images (comic_youtube).
    items += [(f"short-{i + 1}", b) for i, b in enumerate(images.get("short") or [])]
    items += [(f"post-{i + 1}", b) for i, b in enumerate(images.get("post") or [])]
    decoded = [(kind, _png(b64)) for kind, b64 in items if b64]
    # Every image is checked before anything on disk changes. Then a strip
    # re-picked with fewer panels must not leave the old extra panel
    # images behind for publish to pick up.
    for numbered in ("panel", "short", "post"):
        if any(k.startswith(f"{numbered}-") for k, _ in decoded):
            for old in directory.glob(f"{stem}-export-{numbered}-*.png"):
                old.unlink()
    for kind, png_bytes in decoded:
        blob = illus.image_with_metadata(png_bytes, {
            "authorlm:kind": f"comic-{kind.split('-')[0]}", "authorlm:strip": stem,
            "authorlm:alt": alt})
        name = f"{stem}-export-{kind}.png"
        (directory / name).write_bytes(blob)
        out.append(name)
    return {"written": out, "stopped": [], "findings": findings, "alt": alt,
            "post": data["post"]["body"] if data["post"] else ""}


# ------------------------------------------------------------------ publish

def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                          text=True).stdout.strip()


def exports_stale(root: Path, stem: str) -> bool:
    """True when the strip file or its layout changed after the last export,
    so the images on disk no longer show what the strip says."""
    row = root / illus.ILLUS_DIR / f"{stem}-export-row.png"
    if not row.exists():
        return False
    sources = [root / f"{stem}.md", comic.layout_path(root, stem)]
    return any(f.exists() and f.stat().st_mtime > row.stat().st_mtime + 1 for f in sources)


def publish(manuscript: dict, stem: str, dry_run: bool = True) -> dict:
    """Copy the exported strip into the site repo's comics collection on a
    branch, open a PR and merge it, so the strip goes out in one step.
    Pressing Publish is the approval (owner: "we've already approved the
    actual sort of image ... or the full comic strip. So that's the main
    part of the approval"): the strip itself was approved in the editor, and
    sending it to the site is mechanical. Publish only runs on a fresh
    export that passes the final checks, so what merges is what was
    approved. The site deploys from `[publish] deploy_branch`; when `base`
    is another branch, the merge lands there and the status says what is
    left."""
    root = _root(manuscript)
    series = comic.load_series(root)
    pub = series.get("publish") or {}
    repo = Path(str(pub.get("site_repo") or "")).expanduser()
    slug = str(pub.get("site_slug") or "").strip()
    if not slug or not (repo / ".git").exists():
        raise ValueError("series.toml [publish] needs site_repo (a git checkout) and site_slug")
    data = _data(manuscript, stem)
    directory = root / illus.ILLUS_DIR
    row, stack = (directory / f"{stem}-export-row.png", directory / f"{stem}-export-stack.png")
    if not row.exists() or not stack.exists():
        raise LookupError("export the strip first (row and stack images)")
    if exports_stale(root, stem):
        raise ValueError("the strip changed after its export; export again, then publish")
    stops = [f for f in comic.check_strip(root, data, series, final=True) if f["level"] == "stop"]
    if stops:
        raise ValueError("held back: " + "; ".join(f"{f['where']}: {f['text']}" for f in stops))
    panels = [directory / f"{stem}-export-panel-{i + 1}.png" for i in range(len(comic.shown(data)))]
    if not all(p.exists() for p in panels):
        raise LookupError("export the strip again: a panel image is missing")
    number = int((data["strip"] or {}).get("number") or re.match(r"(\d+)", stem).group(1))
    nnn = f"{number:03d}"
    title = (data["strip"] or {}).get("title") or data["title"]
    base = f"/comics/{slug}/{nnn}"
    post = data["post"]["body"].strip() if data["post"] else ""
    fm = {"title": title, "series": series["series"].get("title") or manuscript["name"],
          "number": number, "date": date.today().isoformat(), "post": post,
          "alt": comic.alt_text(data), "row": f"{base}/row.png", "stack": f"{base}/stack.png",
          "panels": [f"{base}/panel-{i + 1}.png" for i in range(len(panels))]}
    entry = f"src/content/comics/{slug}-{nnn}.md"
    files = {entry: "---\n" + "".join(f"{k}: {json.dumps(v, ensure_ascii=False)}\n"
                                      for k, v in fm.items()) + "---\n"}
    copies = {f"public{base}/row.png": row, f"public{base}/stack.png": stack}
    copies.update({f"public{base}/panel-{i + 1}.png": p for i, p in enumerate(panels)})
    branch = f"comic/{slug}-{nnn}"
    plan = {"repo": str(repo), "branch": branch, "entry": entry,
            "files": sorted([*files, *copies]), "frontmatter": fm}
    if dry_run:
        return {"dryRun": True, **plan}
    base_branch = str(pub.get("base") or "main")
    _git(repo, "fetch", "-q", "origin", base_branch)
    work = Path(tempfile.mkdtemp(prefix="comic-publish-"))
    try:
        _git(repo, "worktree", "add", "-q", "-B", branch, str(work), f"origin/{base_branch}")
        for rel, text in files.items():
            (work / rel).parent.mkdir(parents=True, exist_ok=True)
            (work / rel).write_text(text, encoding="utf-8")
        for rel, src in copies.items():
            (work / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, work / rel)
        _git(work, "add", "-A")
        _git(work, "commit", "-q", "-m", f"Add {fm['series']} #{number}: {title}")
        _git(work, "push", "-q", "-u", "origin", branch, "--force-with-lease")
        body = (f"Publishes {fm['series']} #{number}, \"{title}\", to the humor section.\n\n"
                f"{post}\n\nMade with authorlm's strip editor. Merging deploys it.")
        existing = subprocess.run(["gh", "pr", "view", branch, "--json", "url", "-q", ".url"],
                                  cwd=work, capture_output=True, text=True)
        url = existing.stdout.strip() if existing.returncode == 0 else subprocess.run(
            ["gh", "pr", "create", "--head", branch, "--base", base_branch,
             "--title", f"{fm['series']} #{number}: {title}", "--body", body],
            cwd=work, check=True, capture_output=True, text=True).stdout.strip()
        merge = subprocess.run(["gh", "pr", "merge", url, "--merge", "--delete-branch"],
                               cwd=repo, capture_output=True, text=True)
        merge_error = "" if merge.returncode == 0 else \
            " ".join((merge.stderr or merge.stdout).split())[-300:]
        return {"dryRun": False, **plan, "pr": url, "updated": existing.returncode == 0,
                "merged": not merge_error, "mergeError": merge_error, "into": base_branch}
    finally:
        subprocess.run(["git", "worktree", "remove", "--force", str(work)], cwd=repo,
                       capture_output=True)


def _site_target(manuscript: dict, stem: str) -> dict:
    """Where a strip goes on the site: the checkout, the PR branch, the
    branch it merges into, the branch the site deploys from, and the paths
    and public addresses of its page and row image."""
    root = _root(manuscript)
    pub = comic.load_series(root).get("publish") or {}
    repo = Path(str(pub.get("site_repo") or "")).expanduser()
    slug = str(pub.get("site_slug") or "").strip()
    if not slug or not (repo / ".git").exists():
        raise ValueError("series.toml [publish] needs site_repo (a git checkout) and site_slug")
    data = _data(manuscript, stem)
    number = int((data["strip"] or {}).get("number") or re.match(r"(\d+)", stem).group(1))
    nnn = f"{number:03d}"
    # [publish] page_url: the strip's public page, with {slug}, {nnn} and
    # {number} filled in; without it the website step says it cannot check.
    page = str(pub.get("page_url") or "").format(slug=slug, nnn=nnn, number=number)
    origin = re.match(r"https?://[^/]+", page).group(0) if page.startswith("http") else ""
    return {"repo": repo, "slug": slug, "nnn": nnn, "number": number,
            "branch": f"comic/{slug}-{nnn}", "base": str(pub.get("base") or "main"),
            # [publish] deploy_branch: the branch the site is built from (default main).
            "deploy": str(pub.get("deploy_branch") or "main"),
            "row_path": f"public/comics/{slug}/{nnn}/row.png",
            "page": page, "image": f"{origin}/comics/{slug}/{nnn}/row.png" if origin else ""}


def _blob(repo: Path, ref: str, path: str) -> str:
    """The git object id of `path` at `ref`, '' when it is not there."""
    got = subprocess.run(["git", "rev-parse", "--verify", "-q", f"{ref}:{path}"], cwd=repo,
                         capture_output=True, text=True)
    return got.stdout.strip() if got.returncode == 0 else ""


def _fetch_url(url: str) -> tuple[int, bytes]:
    import urllib.error
    import urllib.request
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "authorlm"}),
                                    timeout=15) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, b""


def publish_status(manuscript: dict, stem: str) -> dict:
    """Where a published strip has got to, checked now, step by step:
    exported here; on GitHub (the PR branch, and whether it holds this
    export); merged; in the branch the site deploys from; on the website.
    Each step is "done", "waiting" (not yet), or "unknown" (the check
    itself failed, with the reason). Reads only: it never merges or
    pushes."""
    root = _root(manuscript)
    tgt = _site_target(manuscript, stem)
    repo = tgt["repo"]
    row = root / illus.ILLUS_DIR / f"{stem}-export-row.png"
    steps: list[dict] = []

    def step(name: str, state: str, text: str, url: str = "") -> None:
        steps.append({"step": name, "state": state, "text": text, "url": url})

    if not row.exists():
        step("Exported", "waiting", "Not exported yet.")
    elif exports_stale(root, stem):
        step("Exported", "waiting", "The strip changed after its last export.")
    else:
        step("Exported", "done", "The exported images match the strip.")
    mine = _git(repo, "hash-object", str(row)) if row.exists() else ""
    try:
        _git(repo, "fetch", "-q", "--prune", "origin")
    except subprocess.CalledProcessError as e:
        step("On GitHub", "unknown", f"Could not reach GitHub: {(e.stderr or '').strip()[:200]}")
        return {"checked": now_iso(), "steps": steps, **{k: tgt[k] for k in ("branch", "page")}}
    pr = subprocess.run(["gh", "pr", "view", tgt["branch"], "--json",
                         "url,state,mergedAt,baseRefName"],
                        cwd=repo, capture_output=True, text=True)
    info = json.loads(pr.stdout) if pr.returncode == 0 and pr.stdout.strip() else {}
    url = info.get("url", "")
    on_branch = _blob(repo, f"origin/{tgt['branch']}", tgt["row_path"])
    if not info and not on_branch:
        step("On GitHub", "waiting", "Not sent yet: press Publish.")
    elif on_branch and on_branch != mine:
        step("On GitHub", "waiting", "GitHub has an older version: press Publish to send this one.", url)
    else:
        step("On GitHub", "done", f"Sent, in pull request {url.rsplit('/', 1)[-1]}." if url
             else "Sent.", url)
    state = info.get("state", "")
    if state == "MERGED":
        step("Merged", "done", f"Merged into {info.get('baseRefName') or tgt['base']}.", url)
    elif state == "CLOSED":
        step("Merged", "waiting", "The pull request was closed without merging.", url)
    else:
        step("Merged", "waiting", "Not merged yet: press Publish to send and merge it.", url)
    if tgt["base"] != tgt["deploy"]:
        live = _blob(repo, f"origin/{tgt['deploy']}", tgt["row_path"])
        # The pull request that carries the base branch into the deploy branch, if one is open.
        carry = subprocess.run(["gh", "pr", "list", "--head", tgt["base"], "--base", tgt["deploy"],
                                "--state", "all", "--json", "url", "-q", ".[0].url"],
                               cwd=repo, capture_output=True, text=True)
        step(f"In {tgt['deploy']}", "done" if live and live == mine else "waiting",
             f"In {tgt['deploy']}, which the site is built from." if live == mine and live else
             (f"{tgt['deploy']} has an older version." if live else
              f"Not in {tgt['deploy']} yet: the site is built from {tgt['deploy']}, and "
              f"{tgt['base']} has to be merged into it as well."),
             carry.stdout.strip() if carry.returncode == 0 else "")
    if not tgt["page"]:
        step("On the website", "unknown", "Set [publish] page_url in series.toml to check the site.")
    else:
        try:
            code, _ = _fetch_url(tgt["page"])
            img_code, img = _fetch_url(tgt["image"]) if code == 200 else (0, b"")
        except Exception as e:  # noqa: BLE001 - the step says why
            step("On the website", "unknown", f"Could not reach the site: {e}", tgt["page"])
        else:
            import hashlib
            same = img_code == 200 and row.exists() and \
                hashlib.sha1(b"blob %d\0" % len(img) + img).hexdigest() == mine
            if code != 200:
                step("On the website", "waiting", f"Not on the site yet (the page answers {code}).",
                     tgt["page"])
            elif same:
                step("On the website", "done", "Live, showing this export.", tgt["page"])
            else:
                step("On the website", "waiting", "Live, but showing an older version.", tgt["page"])
    state = comic_youtube.load_state(root, stem)
    shots = comic_youtube.frames(root, stem, "short")
    short = state.get("short") or {}
    if not short.get("id"):
        step("YouTube Short", "waiting", "Not uploaded yet: Publish uploads it.")
    elif shots and short.get("export") != _short_id(manuscript, stem, shots):
        step("YouTube Short", "waiting", "Uploaded, but from an older export or other voices.",
             short["url"])
    else:
        step("YouTube Short", "done", f"Uploaded ({short.get('seconds', '?')} s).", short["url"])
    kit = community_kit(manuscript, stem)
    if not kit["posted"]:
        step("Community post", "waiting", "Post it by hand: the images and text are below.",
             kit["postUrl"])
    else:
        step("Community post", "done" if kit["current"] else "waiting",
             "Posted." if kit["current"] else "Posted, but from an older export.", kit["postUrl"])
    return {"checked": now_iso(), "steps": steps, **{k: tgt[k] for k in ("branch", "page")}}


def _short_id(manuscript: dict, stem: str, shots: list) -> str:
    root = _root(manuscript)
    try:
        number = _site_target(manuscript, stem)["number"]
        sound = comic_voices.sound_id(root, comic.load_series(root), _data(manuscript, stem), number,
                                      stem)
    except (ValueError, LookupError):
        sound = ""
    return comic_youtube.export_id(shots) + sound


def voices(manuscript: dict, stem: str = "") -> dict:
    """The series' characters and the voice each speaks in, the Short's
    sound setting, the music beds, and the one this strip's Short gets."""
    root = _root(manuscript)
    series = comic.load_series(root)
    chars = comic_voices.characters(root)
    for c in chars:
        c["plateUrl"] = _raw_url(manuscript, f"{illus.ILLUS_DIR}/{c['plate']}") if c["plate"] else ""
    try:
        number = _site_target(manuscript, stem)["number"] if stem else 1
    except ValueError:
        number = 1
    use = comic_voices.music_track(root, series, number, stem)
    return {"characters": chars, "sound": comic_voices.sound_mode(series),
            "modes": comic_voices.MODES,
            "tracks": [{"name": p.name, "url": _raw_url(manuscript, str(p.relative_to(root)))
                        if p.is_relative_to(root) else ""}
                       for p in comic_voices.tracks(root, series)],
            "stripMusic": comic_voices.strip_music(root, stem), "music": use.name if use else ""}


def find_voices(search: str, library: bool) -> list[dict]:
    return comic_voices.find_voices(search, library)


def set_voice(manuscript: dict, params: dict) -> dict:
    return comic_voices.set_voice(_root(manuscript), str(params["key"]), str(params["voiceId"]),
                                  str(params.get("voiceName") or ""),
                                  str(params.get("publicOwnerId") or ""),
                                  float(params.get("speed") or 1.0))


def hear_line(manuscript: dict, key: str, text: str) -> dict:
    """The words in the character's voice: a URL the page plays."""
    root = _root(manuscript)
    path = comic_voices.speak(root, key, comic.plain(text)[:400], comic.load_series(root))
    return {"url": _raw_url(manuscript, str(path.relative_to(root)))}


def _words_per_panel(data: dict) -> list[int]:
    return [sum(len(ln.text.split()) for ln in p.lines) for p in comic.shown(data)]


def _short_parts(manuscript: dict, stem: str) -> dict:
    """What a Short is made from, checked: the export's frames, the strip,
    each panel's least time, the site target, and `made_from` (frames plus
    sound), which names the video. The frame bytes are taken here: a later
    export that overwrites the same paths must not change a Short already
    being made (or the id it will record)."""
    root = _root(manuscript)
    series = comic.load_series(root)
    shots = comic_youtube.frames(root, stem, "short")
    if not shots:
        raise LookupError("export the strip again: it has no Short frames yet")
    if exports_stale(root, stem):
        raise ValueError("the strip changed after its export; export again, then publish")
    data = _data(manuscript, stem)
    words = _words_per_panel(data)
    if len(words) != len(shots):
        raise ValueError("export the strip again: its Short frames do not match its panels")
    tgt = _site_target(manuscript, stem)
    shot_bytes = comic_youtube.frame_bytes(shots)
    made_from = (comic_youtube.export_id_of(shot_bytes)
                 + comic_voices.sound_id(root, series, data, tgt["number"], stem))
    if comic_voices.sound_mode(series) in ("voices+music", "voices"):
        missing = comic_voices.missing_voices(root, series, data)
        if missing:
            raise LookupError(f"pick a voice for {', '.join(missing)} in the Voices card first")
    return {"root": root, "series": series, "shots": shots, "shot_bytes": shot_bytes,
            "data": data, "tgt": tgt, "made_from": made_from,
            "seconds": [comic_youtube.seconds_for(w) for w in words]}


PREVIEW_DIR = "comic/previews"   # under _audio/: one video per strip, the newest


def _preview_path(root: Path, stem: str, made_from: str) -> Path:
    return Path(root) / audio.AUDIO_DIR / PREVIEW_DIR / f"{stem}-{made_from}.mp4"


def _make_short(k: dict, stem: str) -> tuple[Path, dict]:
    """The Short's video, made once per `made_from` and kept, so the preview
    the owner watched is the file that is uploaded. Older previews of the
    strip are removed. Frames come from `shot_bytes` (taken with
    `made_from`), not from the live export paths — voicing takes long enough
    that a second Export can overwrite those files before ffmpeg runs."""
    out = _preview_path(k["root"], stem, k["made_from"])
    info = out.with_suffix(".json")
    if not (out.exists() and info.exists()):
        out.parent.mkdir(parents=True, exist_ok=True)
        for old in out.parent.glob(f"{stem}-*"):
            old.unlink()
        with tempfile.TemporaryDirectory(prefix="comic-short-") as folder:
            frozen = Path(folder) / "frames"
            frozen.mkdir()
            shots = []
            for i, blob in enumerate(k["shot_bytes"]):
                dest = frozen / f"{i + 1}.png"
                dest.write_bytes(blob)
                shots.append(dest)
            sound, held, what = comic_voices.soundtrack(k["root"], k["series"], k["data"], k["tgt"]["number"],
                                                        k["seconds"], Path(folder), stem)
            comic_youtube.make_video(shots, held, out, sound)
        info.write_text(json.dumps({"seconds": round(sum(held), 1), "sound": what}), encoding="utf-8")
    return out, json.loads(info.read_text(encoding="utf-8"))


def preview_now(manuscript: dict, stem: str) -> dict:
    """The strip's preview if one is made from the strip as it is now
    ({"current": true, url, seconds, sound}), else {"current": false, "why"}.
    Nothing is made or paid for."""
    try:
        k = _short_parts(manuscript, stem)
    except (LookupError, ValueError) as err:
        return {"current": False, "why": str(err)}
    path = _preview_path(k["root"], stem, k["made_from"])
    info = path.with_suffix(".json")
    if not (path.exists() and info.exists()):
        return {"current": False, "why": ""}
    return {"current": True, "url": _raw_url(manuscript, str(path.relative_to(k["root"]))),
            **json.loads(info.read_text(encoding="utf-8"))}


def short_preview(manuscript: dict, stem: str, workspace: str | None, inline: bool = False) -> dict:
    """Job: the Short as it would be uploaded, to watch on the page first.
    Nothing goes to YouTube; the voices are paid for here, once."""
    k = _short_parts(manuscript, stem)

    def work():
        path, info = _make_short(k, stem)
        return {**info, "url": _raw_url(manuscript, str(path.relative_to(k["root"])))}
    return _job("preview", work, inline=inline, detail={"stem": stem},
                manuscript=manuscript, workspace=workspace)


def youtube_short(manuscript: dict, stem: str, again: bool, workspace: str | None,
                  inline: bool = False) -> dict:
    """Make the strip's Short from its export and upload it (comic_youtube).
    Once per export: a Short already made from this export is reported, not
    uploaded again, unless `again`."""
    k = _short_parts(manuscript, stem)
    root, series, data, tgt, made_from = k["root"], k["series"], k["data"], k["tgt"], k["made_from"]
    state = comic_youtube.load_state(root, stem)
    old = state.get("short") or {}
    if old.get("id") and old.get("export") == made_from and not again:
        return _job("youtube", lambda: {**old, "uploaded": False}, inline=True,
                    detail={"stem": stem}, manuscript=manuscript, workspace=workspace)
    title = (data["strip"] or {}).get("title") or data["title"]
    post = data["post"]["body"] if data["post"] else ""
    body = comic_youtube.short_body(series, title, tgt["number"], post, tgt["page"])

    def work():
        video, info = _make_short(k, stem)
        vid = comic_youtube.upload(video, body, series.get("youtube") or {})
        rec = {"id": vid, "url": f"https://www.youtube.com/shorts/{vid}", "export": made_from,
               "uploaded_at": comic_youtube._now(), **info}
        fresh = comic_youtube.load_state(root, stem)
        if old.get("id") and old.get("id") != vid:
            fresh.setdefault("earlier_shorts", []).append(old)
        fresh["short"] = rec
        comic_youtube.save_state(root, stem, fresh)
        return {**rec, "uploaded": True}
    return _job("youtube", work, inline=inline, detail={"stem": stem, "again": again},
                manuscript=manuscript, workspace=workspace)


def community_posted(manuscript: dict, stem: str, posted: bool) -> dict:
    """Mark the Community post as posted by hand (or not), for this export."""
    root = _root(manuscript)
    state = comic_youtube.load_state(root, stem)
    imgs = comic_youtube.frames(root, stem, "post")
    if posted:
        state["community"] = {"posted_at": comic_youtube._now(),
                              "export": comic_youtube.export_id(imgs) if imgs else ""}
    else:
        state.pop("community", None)
    comic_youtube.save_state(root, stem, state)
    return state.get("community") or {}


def community_kit(manuscript: dict, stem: str) -> dict:
    """What the author needs to post the strip on the channel's Community tab."""
    root = _root(manuscript)
    series = comic.load_series(root)
    data = _data(manuscript, stem)
    imgs = comic_youtube.frames(root, stem, "post")
    try:
        page = _site_target(manuscript, stem)["page"]
    except ValueError:
        page = ""
    channel = str((series.get("youtube") or {}).get("channel_id") or "")
    posted = comic_youtube.load_state(root, stem).get("community") or {}
    return {"images": [_raw_url(manuscript, f"{illus.ILLUS_DIR}/{p.name}") for p in imgs],
            "names": [p.name for p in imgs],
            "text": comic_youtube.community_text(data["post"]["body"] if data["post"] else "", page),
            "postUrl": f"https://www.youtube.com/channel/{channel}/posts" if channel else "",
            "posted": bool(posted),
            "current": bool(posted) and posted.get("export") == (comic_youtube.export_id(imgs) if imgs else "")}


# ------------------------------------------------------------------ dispatch

METHODS = ("keyPanel", "series", "strip", "newStrip", "setTitle", "fitArt", "setExchange", "draft", "review", "pickTake", "setLine",
           "addLine", "deleteLine", "moveLine", "setPanel", "hidePanel", "movePanel", "deletePanel", "restorePanel",
           "variants", "sources", "setSources", "setPost", "saveLayout", "render",
           "pickArt", "renderSheet", "pickSheet", "jobs", "comments", "comment",
           "commentApply", "commentDismiss", "check", "export", "publish", "publishStatus",
           "youtubeShort", "shortPreview", "previewNow", "communityKit", "communityPosted", "voices", "setSound", "setStripMusic", "findVoices",
           "setVoice", "hearLine", "voiceSample", "stripForms", "ruleForm", "mergeStrip")


def dispatch(method: str, params: dict[str, Any], workspace: str | None = None,
             inline: bool = False) -> Any:
    if method not in METHODS:
        raise ValueError(f"unknown method '{method}'")
    if method == "jobs":
        return jobs([str(i) for i in params.get("ids") or []])
    db = api.open_db(workspace)
    manuscript = dict(api.get_manuscript(db, params.get("manuscript")))
    root = _root(manuscript)
    if not comic.is_series(root):
        raise LookupError(f"{manuscript['name']} is not a comic series (no {comic.SERIES_FILE})")

    def factory():
        return api.open_db(workspace)

    stem = str(params.get("stem") or "")
    if method in ("stripForms", "ruleForm", "mergeStrip"):
        # The merge forms on the strip's lines: the Merge forms page's own
        # reading, rulings and merge (`forms_page`, which owns the Doc).
        from . import forms_page
        return forms_page.strip_method(method, params, workspace, db, manuscript)
    if method == "series":
        return {"name": manuscript["name"], "series": comic.load_series(root),
                "cast": _cast(manuscript), "strips": strips(manuscript)}
    if method == "strip":
        return strip_model(manuscript, stem)
    if method == "newStrip":
        return new_strip(db, manuscript, str(params.get("title") or ""),
                         str(params.get("exchange") or ""))
    if method == "setTitle":
        comic.set_title(_file(manuscript, stem), str(params.get("title") or ""))
        return {"title": _data(manuscript, stem)["title"]}
    if method == "setExchange":
        return set_exchange(manuscript, stem, str(params.get("text") or ""))
    if method == "draft":
        return draft(db, manuscript, stem, workspace, inline=inline)
    if method == "review":
        return review(db, manuscript, stem, workspace, inline=inline,
                      target=str(params.get("target") or ""))
    if method == "pickTake":
        out = comic.pick_take(_file(manuscript, stem), int(params["take"]))
        key_panels(manuscript, stem)
        return out
    path = _file(manuscript, stem) if stem else None
    if method == "setLine":
        i, n = int(params["panel"]), int(params["n"])
        p = comic._panel(_data(manuscript, stem), i)
        before = p.lines[n].kind if 0 <= n < len(p.lines) else None
        out = comic.set_line(path, i, n, text=params.get("text"), kind=params.get("kind"),
                             speaker=params.get("speaker"), prompts=_prompts(manuscript))
        if params.get("kind") and before:
            comic.renumber_layout(root, stem, p.key, kind_from=before,
                                  kind_to=str(params["kind"]), n=n)
        return out
    if method == "addLine":
        i = int(params["panel"])
        at = params.get("at")
        out = comic.add_line(path, i, str(params.get("kind") or "speech"),
                             str(params.get("speaker") or ""), str(params.get("text") or ""),
                             prompts=_prompts(manuscript), at=None if at is None else int(at))
        if at is not None:
            key = _data(manuscript, stem)["panels"][i].key
            comic.renumber_layout(root, stem, key, inserted=out["n"],
                                  boxes=params.get("boxes") or None)
        return out
    if method == "deleteLine":
        i, n = int(params["panel"]), int(params["n"])
        key = comic._panel(_data(manuscript, stem), i).key
        out = comic.delete_line(path, i, n, prompts=_prompts(manuscript))
        out["boxes"] = comic.renumber_layout(root, stem, key, removed=n)
        return out
    if method == "moveLine":
        i, n, to = int(params["panel"]), int(params["n"]), int(params["to"])
        key = comic._panel(_data(manuscript, stem), i).key
        order = comic.move_line(path, i, n, to, prompts=_prompts(manuscript))
        comic.move_layout_line(root, stem, key, order)
        return {"order": order}
    if method == "hidePanel":
        key_panels(manuscript, stem)
        p = comic._panel(_data(manuscript, stem), int(params["panel"]))
        return {"hidden": comic.set_hidden(root, stem, p.key, bool(params.get("hidden")))}
    if method == "movePanel":
        return move_panel(db, manuscript, stem, int(params["panel"]), int(params["to"]))
    if method == "deletePanel":
        return delete_panel(db, manuscript, stem, int(params["panel"]))
    if method == "restorePanel":
        return restore_panel(db, manuscript, stem, int(params["at"]), list(params.get("rows") or []))
    if method == "fitArt":
        return fit_art(manuscript, stem, int(params["panel"]), workspace, inline=inline)
    if method == "variants":
        return variants(db, manuscript, stem, int(params["panel"]), int(params["n"]), workspace,
                        inline=inline)
    if method == "sources":
        return sources(db, manuscript)
    if method == "setSources":
        return set_sources(db, manuscript, params.get("sources") or {})
    if method == "setPanel":
        return comic.set_panel_description(path, int(params["panel"]),
                                           str(params.get("description") or ""), root,
                                           _prompts(manuscript))
    if method == "setPost":
        comic.set_post(path, str(params.get("text") or ""))
        return {"ok": True}
    if method == "saveLayout":
        return comic.save_layout(root, stem, params.get("layout") or {})
    if method == "render":
        return render(factory, manuscript, stem, int(params["panel"]),
                      str(params.get("note") or ""), int(params.get("count") or 2),
                      workspace, inline=inline)
    if method == "keyPanel":
        # A panel gets its key (and its prompt file) the first time its
        # balloons are placed, so lettering can come before any art.
        slot = illus.ensure_key(root, _panel_slot(manuscript, stem, int(params["panel"])))
        return {"key": slot["key"]}
    if method == "pickArt":
        p = _data(manuscript, stem)["panels"][int(params["panel"])]
        return pick_art(manuscript, f"{stem}.md", p.key, str(params["name"]))
    if method == "renderSheet":
        return render_sheet(factory, manuscript, str(params["cast"]),
                            str(params.get("note") or ""), int(params.get("count") or 2),
                            params.get("from"), workspace, inline=inline)
    if method == "pickSheet":
        c = next((c for c in _cast(manuscript) if c["id"] == params.get("cast")), None)
        if c is None or not c["key"]:
            raise LookupError("no rendered sheet for that character")
        return pick_art(manuscript, comic.CAST_FILE, c["key"], str(params["name"]))
    if method == "comments":
        return comments(db, manuscript, stem)
    if method == "comment":
        return post_comment(factory, db, manuscript, stem, str(params.get("anchor") or ""),
                            str(params.get("text") or ""), params.get("thread"), workspace,
                            inline=inline)
    if method == "commentApply":
        return apply_comment(factory, db, manuscript, str(params["id"]), workspace,
                             inline=inline)
    if method == "commentDismiss":
        return dismiss_comment(db, manuscript, str(params["thread"]))
    if method == "check":
        return comic.check_strip(root, _data(manuscript, stem), comic.load_series(root),
                                 final=bool(params.get("final")))
    if method == "export":
        return export(manuscript, stem, params.get("images") or {})
    if method == "voices":
        return voices(manuscript, stem)
    if method == "setSound":
        comic_voices.set_sound_mode(root, str(params["sound"]))
        return voices(manuscript, stem)
    if method == "setStripMusic":
        comic_voices.set_strip_music(root, stem, str(params.get("music") or ""))
        return voices(manuscript, stem)
    if method == "findVoices":
        return find_voices(str(params.get("search") or ""), bool(params.get("library")))
    if method == "setVoice":
        return set_voice(manuscript, params)
    if method == "voiceSample":
        root = _root(manuscript)
        path = comic_voices.sample(root, str(params.get("url") or ""))
        return {"url": _raw_url(manuscript, str(path.relative_to(root)))}
    if method == "hearLine":
        return hear_line(manuscript, str(params["key"]), str(params["text"]))
    if method == "previewNow":
        return preview_now(manuscript, stem)
    if method == "shortPreview":
        return short_preview(manuscript, stem, workspace, inline=inline)
    if method == "youtubeShort":
        return youtube_short(manuscript, stem, bool(params.get("again")), workspace, inline=inline)
    if method == "communityKit":
        return community_kit(manuscript, stem)
    if method == "communityPosted":
        return community_posted(manuscript, stem, params.get("posted", True) is not False)
    if method == "publishStatus":
        return publish_status(manuscript, stem)
    if method == "publish":
        return publish(manuscript, stem, dry_run=params.get("dryRun", True) is not False)
    raise ValueError(method)
