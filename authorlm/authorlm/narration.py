"""The audiobook page's Narration view: which paid ElevenLabs voices read
the book, and several chapters generated or joined in one go.

The owner generates a book from the phone (2026-12-04: "I could generate
like one paragraph at a time ... but I don't think I could generate the
entire book at a time"; "I at least need to know which voices will be used
and be able to look at their samples"). Functions over an open
`audiobook.Session`, which owns the one job queue:

- `chapters` is the list to choose from: what is left in each, what each
  cast row reads there, and the parts `toc.toml` nests them in. Disk only,
  so the page may poll it.
- `voices` adds what ElevenLabs says of each cast voice and the characters
  left on the account. Read-only calls, remembered for ten minutes.
- `generate` queues one ordinary generate job per chapter, under one batch
  number. It spends only what the page showed: the total is worked out
  again here, against an account balance read at that moment, and nothing
  is queued when it is larger than what was confirmed, larger than the
  balance, or needs a voice the account cannot reach.
- `join` queues a stitch job per chosen chapter that is complete and not
  already joined as it stands.
- `stop` withdraws what waits and ends the running generate job between
  two paragraphs.

A failed chapter is one failed job; the next runs. Nothing is retried on
its own, and no road here re-renders a paragraph that has a take
(generation.py's guard 2), so running a batch again pays only for what is
still missing. The queue lives in the server's memory: a restart drops
what waits and keeps every finished take.
"""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote

from . import audio
from . import generation as gen
from .structure import parse_toc_tree

VOICE_KEPT_SECS = 600        # a voice ElevenLabs answered for
GONE_KEPT_SECS = 30          # one it did not know: asked again soon
ACCOUNT_KEPT_SECS = 60
PENDING = ("queued", "running")
PAID = ("generate", "retake")


# ------------------------------------------------------------ the chapters

def _loaded(root: Path, book: dict) -> list[dict]:
    return [gen.load_chapter(root, book, stem) for stem, _ in gen.chapter_files(book)]


def _parts(manuscript: dict, chapters: list[dict]) -> dict[str, tuple[int, list[str]]]:
    """stem → (depth, the stems nested under it), from toc.toml's `parent`."""
    toc = Path(manuscript["path"]) / "toc.toml"
    tree = parse_toc_tree(toc.read_text(encoding="utf-8")) if toc.exists() else []
    stem_of = {c.get("file"): c["stem"] for c in chapters}
    out: dict[str, tuple[int, list[str]]] = {}
    for i, (name, depth) in enumerate(tree):
        if name not in stem_of:
            continue
        under: list[str] = []
        for other, d in tree[i + 1:]:
            if d <= depth:
                break
            if other in stem_of:
                under.append(stem_of[other])
        out[stem_of[name]] = (depth, under)
    return out


def _by_voice(chapter: dict, left: set[str]) -> dict[str, dict]:
    """cast key → the paragraphs it reads in the chapter, and what is left."""
    out: dict[str, dict] = {}
    unpaid = set(left)
    for s in gen.speech_of(chapter):
        row = out.setdefault(s["cast"], {"paragraphs": 0, "left": 0, "charactersLeft": 0})
        row["paragraphs"] += 1
        if s["id"] in unpaid:          # a repeated paragraph is one take
            unpaid.discard(s["id"])
            row["left"] += 1
            row["charactersLeft"] += len(s["text"])
    return out


def joined_url(session, stem: str, state: dict | None = None) -> str | None:
    """The chapter's joined file, with its time in the address, so a file
    joined again is never the old one out of the browser's cache."""
    root = session.root
    quality = gen.load_book(root)["quality"]
    rel = (state or gen.load_state(root, stem))["stitched"].get(quality)
    if not rel or not (root / rel).exists():
        return None
    return (f"/stitched/{stem}.mp3?m={quote(session.manuscript['name'])}"
            f"&at={int((root / rel).stat().st_mtime)}")


def chapters(session) -> dict[str, Any]:
    root = session.root
    book = gen.load_book(root)
    loaded = _loaded(root, book)
    parts = _parts(session.manuscript, loaded)
    quality = book["quality"]
    rows = []
    for c in loaded:
        stem = c["stem"]
        state = gen.load_state(root, stem)
        plan = gen.plan(root, book, c, None, True, False)
        speech = gen.speech_of(c)
        url = joined_url(session, stem, state)
        depth, under = parts.get(stem, (0, []))
        rows.append({
            "stem": stem, "title": c.get("title", stem), "depth": depth, "under": under,
            "total": len(speech), "left": len(plan["ids"]),
            "charactersLeft": plan["characters"],
            "voices": _by_voice(c, set(plan["ids"])),
            "joinedUrl": url,
            "joinStale": bool(url and state["stitchKeys"].get(quality) != gen.stitch_key(c)),
            "durationSecs": state.get("durationSecs") if url else None})
    return {"manuscript": session.manuscript["name"], "title": book.get("title", ""),
            "chapters": rows, "account": session.account, "jobs": session.jobs(),
            "pendingCharacters": _pending_characters(session),
            "changed": gen.export_staleness(session.manuscript)["stale"]}


# -------------------------------------------------------------- the voices

def _ask_voice(session, voice_id: str) -> dict | None:
    """What ElevenLabs says of a voice (None: it has no such voice for
    this account), remembered. Raises AudioError when it cannot be asked."""
    seen = session.voices_seen.get(voice_id)
    if seen and time.monotonic() - seen[0] < (VOICE_KEPT_SECS if seen[1] else GONE_KEPT_SECS):
        return seen[1]
    found = session.client().voice(voice_id)
    session.voices_seen[voice_id] = (time.monotonic(), found)
    return found


def _read_account(session) -> None:
    if session.account is None or time.monotonic() - session.account_read > ACCOUNT_KEPT_SECS:
        session._read_account()


def _book_take(session, loaded: list[dict], quality: str, key: str,
               voice_id: str) -> dict | None:
    """A paragraph of this book already recorded in the voice, of a length
    worth hearing: by the cast row itself, else by another row with the
    same voice."""
    root = session.root
    best: tuple | None = None
    for c in loaded:
        state = gen.load_state(root, c["stem"])
        for i, s in enumerate(gen.speech_of(c), start=1):
            rel = gen.take_of(root, state, s["id"], quality) if s["voiceId"] == voice_id else None
            if not rel:
                continue
            rank = (s["cast"] != key, abs(len(s["text"]) - 220))
            if best is None or rank < best[0]:
                best = (rank, c, i, s, rel)
    if best is None:
        return None
    _rank, c, ordinal, s, rel = best
    return {"stem": c["stem"], "title": c.get("title", c["stem"]), "ordinal": ordinal,
            "url": gen.take_url(root, session.manuscript["name"], c["stem"], s["id"], rel)}


def voices(session) -> dict[str, Any]:
    """Every cast row the book uses, in the order it is first heard:
    `state` is ok, gone (the account cannot reach it), none (the row has no
    Voice ID) or unknown (ElevenLabs could not be asked; `detail` says why)."""
    root = session.root
    book = gen.load_book(root)
    loaded = _loaded(root, book)
    home = Path(session.manuscript["path"])
    cast, _warnings = audio.load_cast(home, audio.load_config(home))
    notes = {k: v["note"] for k, v in cast.items()}
    rows: dict[str, dict] = {}
    for c in loaded:
        for s in gen.speech_of(c):
            row = rows.setdefault(s["cast"], {
                "key": s["cast"], "voiceName": s.get("voiceName", ""),
                "voiceId": s["voiceId"], "note": notes.get(s["cast"], ""), "settings": []})
            # A [Voice:] tag may change a setting for a few paragraphs, so
            # what is sent is counted from the paragraphs, not the row.
            sent = {"model": s["model"], "stability": s["stability"],
                    "similarity": s["similarity"], "speed": s.get("speed", 1.0)}
            same = next((x for x in row["settings"]
                         if all(x[k] == v for k, v in sent.items())), None)
            if same:
                same["paragraphs"] += 1
            else:
                row["settings"].append({**sent, "paragraphs": 1})
    trouble = ""
    for row in rows.values():
        row["settings"].sort(key=lambda x: -x["paragraphs"])
        row["state"], row["detail"], row["sampleUrl"], row["accountName"] = "ok", "", None, ""
        row["fromBook"] = _book_take(session, loaded, book["quality"], row["key"],
                                     row["voiceId"])
        if not row["voiceId"].strip():
            row["state"] = "none"
            continue
        if trouble:                    # one silence is enough to wait for
            row["state"], row["detail"] = "unknown", trouble
            continue
        try:
            found = _ask_voice(session, row["voiceId"])
        except (audio.AudioError, OSError) as err:
            trouble = str(err)
            row["state"], row["detail"] = "unknown", trouble
            continue
        if found is None:
            row["state"] = "gone"
            continue
        row["accountName"] = found["name"]
        model = row["settings"][0]["model"]
        if found["models"] and model not in found["models"]:
            row["detail"] = (f"ElevenLabs does not list {model} among the models this "
                             "voice was tuned for. Its own sample may sound different "
                             "from the book: listen to one from this book.")
        if found["preview_url"]:
            row["sampleUrl"] = (f"/voice-sample/{quote(row['key'], safe='')}.mp3"
                                f"?m={quote(session.manuscript['name'])}")
    _read_account(session)
    return {"voices": list(rows.values()), "account": session.account,
            "preview": session.preview_voice()}


def sample_file(session, key: str) -> Path | None:
    """ElevenLabs' own sample for a cast row's voice, fetched once and kept
    in the Mac's temporary folder (never in the manuscript)."""
    row = gen.load_book(session.root).get("cast", {}).get(key)
    if not row or not re.fullmatch(r"[A-Za-z0-9]+", row["voiceId"]):
        return None
    found = _ask_voice(session, row["voiceId"])
    if not found or not found["preview_url"]:
        return None
    mark = hashlib.sha256(found["preview_url"].encode()).hexdigest()[:12]
    path = (Path(tempfile.gettempdir()) / "authorlm-voice-samples"
            / f"{row['voiceId']}-{mark}.mp3")
    if not path.exists():
        data = session.client().voice_sample(found["preview_url"])
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, part = tempfile.mkstemp(dir=path.parent)
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(part, path)
    return path


# --------------------------------------------------- several chapters at once

def _pending(session) -> list[dict]:
    with session._lock:
        return [dict(j) for j in session._jobs if j["state"] in PENDING]


def _pending_characters(session) -> int:
    return sum(j["characters"] - j.get("charactersDone", 0)
               for j in _pending(session) if j["kind"] in PAID)


def _batch_number(session, pending: list[dict]) -> int:
    """Chapters added while a batch runs join it; otherwise a new one."""
    if not any(j.get("batch") == session.batch for j in pending):
        session.batch += 1
    return session.batch


def _chosen(session, stems: list[str]) -> tuple[dict, list[dict]]:
    book = gen.load_book(session.root)
    for stem in stems:
        gen.load_chapter(session.root, book, stem)    # names an unknown one
    return book, [c for c in _loaded(session.root, book) if c["stem"] in set(stems)]


def generate(session, stems: list[str], confirmed: int) -> dict[str, Any]:
    """Queue a generate job for every chosen chapter with something left.
    `confirmed` is the number of characters the page showed beside the
    button. Nothing is queued unless all of it may be."""
    with session._batch_lock:
        if gen.export_staleness(session.manuscript)["stale"]:
            raise ValueError("the manuscript changed and is being exported again; "
                             "nothing was queued. Look at the totals in a few seconds "
                             "and confirm them then")
        book, chosen = _chosen(session, stems)
        pending = _pending(session)
        waiting = {(j["stem"], i) for j in pending if j["kind"] in PAID for i in j["ids"]}
        plans: list[tuple[dict, list[str], int]] = []
        for c in chosen:
            ids = [i for i in gen.plan(session.root, book, c, None, True, False)["ids"]
                   if (c["stem"], i) not in waiting]
            if ids:
                size = {s["id"]: len(s["text"]) for s in gen.speech_of(c)}
                plans.append((c, ids, sum(size[i] for i in ids)))
        if not plans:
            if any(j["stem"] in stems and j["kind"] in PAID for j in pending):
                return session.jobs()  # the same tap sent twice by a weak connection
            raise ValueError("nothing to generate: every paragraph of these chapters "
                             "has its recording")
        total = sum(n for _c, _ids, n in plans)
        if total > confirmed:
            raise ValueError(f"these chapters now need {total:,} characters, more than the "
                             f"{confirmed:,} you confirmed; nothing was queued. Look at "
                             "the totals and confirm them again")
        _check_voices(session, plans)
        session._read_account()
        if session.account is None:
            raise ValueError("the characters left on the ElevenLabs account could not be "
                             "read, so nothing was queued. Try again in a moment")
        owed = _pending_characters(session)
        left = session.account["remaining"]
        if total + owed > left:
            raise ValueError(
                f"these chapters need {total:,} characters"
                + (f" and {owed:,} are already queued" if owed else "")
                + f", but the account has {left:,} left; nothing was queued. "
                "Choose fewer chapters")
        number = _batch_number(session, pending)
        for c, ids, _n in plans:
            session.enqueue("generate", stem=c["stem"], ids=ids, batch=number)
    return session.jobs()


def _check_voices(session, plans: list[tuple[dict, list[str], int]]) -> None:
    used: dict[str, dict] = {}
    for c, ids, _n in plans:
        wanted = set(ids)
        for s in gen.speech_of(c):
            if s["id"] in wanted:
                audio.require_paid_voice(s["voiceId"], s["cast"])
                used.setdefault(s["voiceId"], s)
    for voice_id, s in used.items():
        try:
            found = _ask_voice(session, voice_id)
        except (audio.AudioError, OSError) as err:
            raise ValueError("ElevenLabs could not be asked about the voices, so nothing "
                             f"was queued: {err}") from None
        if found is None:
            raise ValueError(f"the ElevenLabs account can no longer reach the voice "
                             f"{s.get('voiceName') or voice_id} ({s['cast']}); nothing was "
                             "queued. Choose another voice for that role in _audio/cast.md")


def join(session, stems: list[str]) -> dict[str, Any]:
    """Queue a stitch job for every chosen chapter that is complete and not
    already joined as it stands."""
    with session._batch_lock:
        _book, chosen = _chosen(session, stems)
        wanted = {c["stem"] for c in chosen}
        pending = _pending(session)
        waiting = {j["stem"] for j in pending if j["kind"] == "stitch"}
        ready = [r["stem"] for r in chapters(session)["chapters"]
                 if r["stem"] in wanted and not r["left"]
                 and (not r["joinedUrl"] or r["joinStale"])]
        todo = [s for s in ready if s not in waiting]
        if not todo:
            if ready:
                return session.jobs()
            raise ValueError("nothing to join: each chosen chapter is joined already or "
                             "still has paragraphs to generate")
        number = _batch_number(session, pending)
        for stem in todo:
            session.enqueue("stitch", stem=stem, batch=number)
    return session.jobs()


def stop(session) -> dict[str, Any]:
    """Withdraw every generate, retake and stitch job that has not started,
    and end the running generate between two paragraphs. The paragraph being
    read is finished and kept: it is already paid for."""
    with session._lock:
        for j in session._jobs:
            if j["kind"] not in (*PAID, "stitch"):
                continue
            if j["state"] == "queued":
                j.update(state="stopped", finishedAt=gen.now_stamp(),
                         message="stopped before it started; nothing spent")
            elif j["state"] == "running" and j["kind"] in PAID:
                j["stop"] = True
    return session.jobs()


def still_there(session, job: dict) -> list[str]:
    """The job's paragraphs that are still in the chapter when its turn
    comes. A long batch gives the owner time to edit a later chapter; a
    paragraph edited since the confirm has a new id, and is left for the
    next generate instead of being paid for in its old words."""
    if gen.export_staleness(session.manuscript)["stale"]:
        audio.export(session.db, session.manuscript)
    chapter = gen.load_chapter(session.root, gen.load_book(session.root), job["stem"])
    now = {s["id"] for s in gen.speech_of(chapter)}
    return [i for i in job["ids"] if i in now]


def batch_view(jobs: list[dict], number: int) -> dict[str, Any] | None:
    """The latest batch as the page paints it: totals over its generate
    jobs, and every chapter's own line."""
    mine = [j for j in jobs if number and j.get("batch") == number]
    if not mine:
        return None
    paid = [j for j in mine if j["kind"] == "generate"]
    return {
        "id": number, "active": any(j["state"] in PENDING for j in mine),
        "stopping": any(j["state"] == "running" and j.get("stop") for j in mine),
        "paragraphs": sum(j["of"] for j in paid), "done": sum(j["done"] for j in paid),
        "characters": sum(j["characters"] for j in paid),
        "charactersDone": sum(j.get("charactersDone", 0) for j in paid),
        "jobs": [{k: j.get(k) for k in ("id", "kind", "stem", "title", "state", "done",
                                        "of", "message", "characters")}
                 | {"charactersDone": j.get("charactersDone", 0)} for j in mine]}
