"""The audiobook page's backend — the one surface for reviewing previews
and takes and triggering renders, on the phone and on the Mac
(docs/audiobook-review-design.md §3).

Served by `authorlm audio serve` (audiobook_server.py) exactly like the
pronunciation workbench: a loopback port, one compiled page
(`authorlm/audiobook_dist/index.html`, built from `web/audiobook/`), and
`{method, params}` posted to `/api/audiobook`, which is `dispatch`
below. The phone reaches it over Tailscale (`tailscale serve`), which
nothing here knows about.

**One worker.** Every act that writes — refresh (export + previews),
preview, generate, retake, stitch — is a job on one queue drained by one
thread, in order. The refresh never consults the Doc: reconciliation stays
in chat (author's ruling 2026-09-26) and lands on disk, where the stale
banner sees it like any local edit.
Two taps on the same paragraph become two jobs, and the second finds
the take present and does nothing (generation.py's guard 2). The page
polls `status` and paints progress. A card's text can be edited on the
page (`source` / `edit`, 2026-10-26): the markdown block is rewritten in
the manuscript file and a refresh follows, so the paragraph returns
under a new id with nothing rendered — stale by construction. A saved
edit to a file with a tab also queues a push of that file behind the
refresh (2026-11-12), which goes up only while the Doc side has not
moved; otherwise it is held back and named, with the Merge forms page
to settle it. Nothing here spends until a
generate or retake job runs, and each one is the author's tap.
A card also takes a comment or a question (para_comments.py, 2026-12-15):
an agent answers it on a thread of its own, off this queue, with words, a
form on the Merge forms page, an inline edit through `edit`, or a prompt
to take to a chat session.
The Narration view (narration.py) puts several chapters on the same queue
under one batch number, and can stop them.
"""

from __future__ import annotations

import json
import queue
import re
import tempfile
import threading
import time
import traceback
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote, unquote

from . import api
from . import audio
from . import generation as gen
from . import narration
from . import para_comments

# A test injects a stub ElevenLabs client and a stub preview renderer.
CLIENT_FACTORY: Callable[[], audio.ElevenLabs] | None = None
PREVIEW_RENDERER: Callable[[Path, dict, str, int], Path] | None = None

METHODS = ("manuscripts", "status", "refresh", "preview", "generate", "retake",
           "stitch", "jobs", "source", "edit", "push", "pull", "previewVoice",
           "narration", "narrationVoices", "generateChapters", "joinChapters", "stop",
           *para_comments.METHODS)
# The page's preview-voice drop-down offers these beside whatever
# audiobook.toml names (2026-11-16: "the current voice and the Alex voice").
PREVIEW_VOICE_CHOICES = ("Jamie (Premium)", "Alex")


def installed_say_voices() -> set[str] | None:
    """The voices `say -v '?'` lists, or None where there is no `say`."""
    import shutil
    import subprocess
    if not shutil.which("say"):
        return None
    try:
        out = subprocess.run(["say", "-v", "?"], capture_output=True, text=True,
                             timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    return {m.group(1).strip() for m in re.finditer(r"^(.+?)\s{2,}\w\w[_-]\w+", out, re.M)}


INSTALLED_VOICES: Callable[[], set[str] | None] = installed_say_voices
_SESSIONS: dict[tuple, "Session"] = {}
RECENT_JOBS = 20


def app_html() -> str:
    path = Path(__file__).parent / "audiobook_dist" / "index.html"
    if not path.exists():
        raise RuntimeError("the audiobook page has not been built — "
                           "cd web/audiobook && npm install && npm run build")
    return path.read_text(encoding="utf-8")


def listen_voices(manuscript: dict) -> dict:
    """The voices a Listen button may read in: the manuscript's preview
    voice first, then the page's other offered voices; `missing` names
    those not installed on this Mac."""
    current, _rate = gen.preview_settings(manuscript)
    choices = [current] + [v for v in PREVIEW_VOICE_CHOICES if v != current]
    have = INSTALLED_VOICES()
    return {"current": current, "choices": choices,
            "missing": [v for v in choices if have is not None and v not in have]}


def render_pasted_preview(manuscript: dict, markdown: str,
                          voice: str | None = None) -> bytes:
    """Render a free preview without saving a source, a chapter preview or a
    take. `voice` picks one of `listen_voices` for this listen only; the
    manuscript's preview voice in audiobook.toml is left as it is."""
    spoken = audio.pasted_speech(markdown)
    if not spoken:
        raise ValueError("Paste some text to listen to.")
    default, rate = gen.preview_settings(manuscript)
    if voice and voice != default:
        offered = listen_voices(manuscript)
        if voice not in offered["choices"]:
            raise ValueError(f"not an offered voice: {voice}")
        if voice in offered["missing"]:
            raise ValueError(f"{voice} is not installed on this Mac")
    voice = voice or default
    with tempfile.TemporaryDirectory(prefix="authorlm-try-text-") as directory:
        renderer = PREVIEW_RENDERER or gen.render_preview
        return renderer(Path(directory), {"id": "paste", "text": spoken},
                        voice, rate).read_bytes()


class Session:
    """The open manuscript, its job queue, and the worker that drains it."""

    def __init__(self, workspace: str | None, manuscript: str | None,
                 db=None, inline: bool = False) -> None:
        self.workspace = workspace
        self.db = db or api.open_db(workspace)
        self.manuscript = api.get_manuscript(self.db, manuscript)
        self.inline = inline          # tests: run each job in the caller
        self._client: audio.ElevenLabs | None = None
        self._lock = threading.Lock()
        self._queue: "queue.Queue[dict]" = queue.Queue()
        self._jobs: list[dict] = []   # every job, newest last
        self._next_id = 1
        self.running: dict | None = None
        # The page never touches the Doc (author's ruling 2026-09-26:
        # reconciliation stays in chat); a pull lands on disk and the
        # stale banner picks it up like any local edit.
        # The last Push or Pull from this page, said in words ("" until
        # one runs); `at` is the tab's pushed_at stamp, read per poll.
        self.doc: dict = {"state": "", "detail": "", "at": None}
        # The Push button (author's ask 2026-10-26): the open chapter's
        # files go to their tabs of the master Doc, and the line under the
        # dropdown reads "pushed <when>" from the stamp push_doc leaves.
        self.account: dict | None = None
        self.account_read = 0.0       # time.monotonic() of the last read
        # The Narration view (narration.py): what ElevenLabs said of each
        # voice, the latest batch's number, and the lock that makes one
        # confirm one batch.
        self.voices_seen: dict[str, tuple[float, dict | None]] = {}
        self.batch = 0
        self._batch_lock = threading.Lock()
        # What the page knows about a file whose tab it did not push
        # (2026-11-12): file -> {state, message}. Set when an automatic
        # push, a Push or a Pull finds the Doc side moved or forms
        # waiting; cleared when the file goes up or comes down. Read with
        # no call to Google, so the edit box can warn before an edit.
        self.held: dict[str, dict] = {}
        if not inline:
            threading.Thread(target=self._drain, daemon=True,
                             name="audiobook-worker").start()
            threading.Thread(target=self._watch_sources, daemon=True,
                             name="audiobook-watch").start()

    # ------------------------------------------------------- helpers

    @property
    def root(self) -> Path:
        return audio.audio_dir(self.manuscript)

    def client(self) -> audio.ElevenLabs:
        if self._client is None:
            self._client = (CLIENT_FACTORY() if CLIENT_FACTORY
                            else audio.ElevenLabs(audio.api_key()))
        return self._client

    def _read_account(self) -> None:
        self.account_read = time.monotonic()
        try:
            sub = self.client().subscription()
            self.account = {"used": sub["used"], "limit": sub["limit"],
                            "remaining": max(sub["limit"] - sub["used"], 0),
                            "at": gen.now_stamp()}
        except (audio.AudioError, OSError):
            self.account = None

    # ---------------------------------------------------------- preview voice

    def preview_voice(self) -> dict:
        return listen_voices(self.manuscript)

    def set_preview_voice(self, voice: str) -> dict:
        """Write the chosen voice into [preview] voice in audiobook.toml,
        changing that one line and keeping the author's comments, then
        clear the previews made with the old voice."""
        if voice not in self.preview_voice()["choices"]:
            raise ValueError(f"not an offered preview voice: {voice!r}")
        if voice in self.preview_voice()["missing"]:
            # `say -v` with a voice not on the Mac reads in the system
            # voice without a word of warning (2026-11-16, Alex).
            raise ValueError(f"{voice} is not installed on this Mac: add it in System "
                             "Settings > Accessibility > Spoken Content > System voice "
                             "> Manage Voices, then choose it again")
        path = self.root / audio.CONFIG_FILENAME
        path.write_text(_with_preview_voice(path.read_text(encoding="utf-8"),
                                            voice), encoding="utf-8")
        _voice, rate = gen.preview_settings(self.manuscript)
        cleared = gen.check_preview_voice(self.root, voice, rate)
        return {**self.preview_voice(), "cleared": cleared}

    # ---------------------------------------------------------- reads

    def status(self, stem: str | None = None) -> dict:
        """Everything the page paints: the book's chapter list with
        counts, one chapter in full when `stem` is given, the Doc state
        from the last refresh, the jobs, the account."""
        root = self.root
        book = gen.load_book(root)
        # Every audio url names its manuscript, so one page can hold any
        # of them (the server falls back to its -m only when none is named).
        m = f"?m={quote(self.manuscript['name'])}"
        chapters: list[dict] = []
        for st, _rel in gen.chapter_files(book):
            c = gen.chapter_status(root, book, gen.load_chapter(root, book, st))
            chapters.append({k: c[k] for k in ("stem", "title", "total", "generated",
                                               "previewed", "remaining",
                                               "remainingCharacters", "stitched",
                                               "stitchStale")})
        out: dict[str, Any] = {
            "book": {"title": book.get("title", ""), "quality": book["quality"],
                     "exportedAt": book.get("generatedAt"), "chapters": chapters,
                     "manuscript": self.manuscript["name"]},
            "chapter": None, "doc": self._doc_state(stem), "account": self.account,
            "export": gen.export_staleness(self.manuscript),
            "jobs": self.jobs(),
            "previewVoice": self.preview_voice(),
        }
        if stem:
            chapter = gen.load_chapter(root, book, stem)
            full = gen.chapter_status(root, book, chapter)
            texts = {s["id"]: s for s in gen.speech_of(chapter)}
            voice = out["previewVoice"]["current"]
            for sec in full["sections"]:
                sp = texts[sec["id"]]
                sec.update({
                    "text": sp["text"], "voiceName": sp.get("voiceName", ""),
                    "level": sp.get("level"),
                    "pronunciations": sp.get("pronunciations", []),
                    # Every paragraph can be heard: a missing preview
                    # renders when it is asked for (gen.ensure_preview).
                    "previewUrl": f"/preview/{stem}/{sec['id']}.mp3{m}&v={quote(voice)}",
                    "takeUrl": (gen.take_url(root, self.manuscript["name"], stem,
                                             sec["id"], sec["take"])
                                if sec["take"] else None),
                })
            full["stitchedUrl"] = narration.joined_url(self, stem)
            full["inRetailSample"] = [sid for sid in book.get("retailSample", [])
                                      if sid in texts]
            out["chapter"] = full
            try:
                _c, names = self._chapter_files(stem)
            except (audio.AudioError, OSError, KeyError, LookupError):
                names = []
            with self._lock:
                out["held"] = [{"file": n, **self.held[n]} for n in names
                               if n in self.held]
            if out["held"]:
                out["formsLink"] = self.forms_link()
        return out

    # ------------------------------------------------- editing a card

    def _chapter_files(self, stem: str) -> tuple[dict, list[str]]:
        chapter = gen.load_chapter(self.root, gen.load_book(self.root), stem)
        return chapter, [chapter["file"], *chapter.get("continuations", [])]

    def _locate(self, stem: str, section_id: str) -> tuple[dict, dict, dict | None]:
        """Resolve a card to its raw markdown block. Match is by section
        id (voice + pronunciations + text), not spoken text alone — two
        identical lines under different `[Voice:]` tags are different
        cards (2026-11-01)."""
        chapter, names = self._chapter_files(stem)
        speech = next((s for s in gen.speech_of(chapter) if s["id"] == section_id),
                      None)
        if speech is None:
            raise LookupError(f"no paragraph {section_id} in {stem}")
        root = Path(self.manuscript["path"])
        config = audio.load_config(root)
        cast, _ = audio.load_cast(root, config)
        text_default = config["text"]["voice"]
        chapter_voices = {c["file"]: c["voice"]
                          for c in config.get("chapter", [])}
        defaults = {
            chapter["file"]: chapter.get("voiceDefault") or text_default,
            **{n: chapter_voices.get(n, text_default)
               for n in chapter.get("continuations", [])},
        }
        pron_path = root / audio.pron.FILENAME
        rules = audio.pronunciation_rules(
            pron_path.read_text(encoding="utf-8") if pron_path.exists() else "")
        found = audio.locate_block(
            root, names, config, speech["text"], speech.get("kind", "paragraph"),
            want_id=section_id, cast=cast, default_keys=defaults, rules=rules)
        return chapter, speech, found

    def source(self, stem: str, section_id: str) -> dict:
        """The raw markdown behind one card, for the edit box: `{file,
        line, markdown}`. Refuses by name when no block of the chapter's
        files says the section whole (then the file is the place to edit)."""
        chapter, _speech, found = self._locate(stem, section_id)
        if found is None:
            raise LookupError(f"¶ {gen.ordinal_of(chapter, section_id)} of {stem} is "
                              "not one block of the file (a tag the audio strips, "
                              "or a list read item by item) — edit it in the file")
        out = {k: found[k] for k in ("file", "line", "markdown")}
        # The warning before an edit: only what this page already knows
        # (no call to Google on opening the box).
        with self._lock:
            known = self.held.get(found["file"])
        if known:
            out["warning"] = known["message"]
            out["link"] = self.forms_link()
        return out

    def edit(self, stem: str, section_id: str, markdown: str) -> dict:
        """Write the edited markdown over the paragraph in its file, then
        refresh. The id hashes the text, so the edited paragraph comes back
        under a new id with no preview and no take: its preview renders
        on the next play, and its take waits for a Generate tap. The
        paragraph is relocated now, not when the box opened: a save after
        the file moved underneath is refused, never written blind."""
        chapter, _speech, found = self._locate(stem, section_id)
        if found is None:
            raise LookupError(f"¶ {gen.ordinal_of(chapter, section_id)} of {stem} "
                              "has changed on disk — reload and edit again")
        root = Path(self.manuscript["path"])
        if markdown.replace("\r\n", "\n").strip("\n") == found["markdown"]:
            return {"file": found["file"], "line": found["line"], "changed": False,
                    "job": None}
        audio.replace_block(root, found, markdown)
        job = self.enqueue("refresh", stem=stem)
        return {"file": found["file"], "line": found["line"], "changed": True,
                "job": job, "push": self._queue_autopush(stem, found["file"])}

    def forms_link(self) -> str:
        return f"#{quote(self.manuscript['name'])}/forms"

    def _queue_autopush(self, stem: str, name: str) -> dict | None:
        """After a saved edit (2026-11-12): queue a push of the edited
        file behind the refresh, so the Doc follows the page and the two
        do not drift into a conflict. Local reads only, so the save stays
        as fast as it was; the job asks Google. Not queued for a file
        with no tab or never pushed (its first push stays the Push
        button), nor when one for the same file already waits."""
        from . import gdocs

        try:
            links = gdocs._mapping(self._thread_db(), self.manuscript).get(
                "gdocs", {})
        except (OSError, KeyError, LookupError):
            return None
        entry = links.get(name)
        if not (links.get("_master_id") and isinstance(entry, dict)
                and entry.get("tab_id") and entry.get("pushed_hash")):
            return None
        with self._lock:
            if any(j["kind"] == "autopush" and j["state"] == "queued"
                   and j.get("file") == name for j in self._jobs):
                return None
        return self.enqueue("autopush", stem=stem, file=name)

    def _thread_db(self):
        """A connection for the calling thread: `self.db` belongs to the
        thread that opened the session, and SQLite refuses it elsewhere
        (the server answers each request on its own thread, the worker
        on another). The jobs before the Doc line never read the
        database; the Doc line and the push do."""
        return api.open_db(self.workspace)

    def _doc_state(self, stem: str | None) -> dict:
        """The Doc line: when the open chapter's files were last pushed
        (`gdocs.pushed_at`), the manuscript's newest push when no chapter
        is open, and the state the session reports."""
        from . import gdocs
        try:
            db = self._thread_db()
            if stem:
                _chapter, names = self._chapter_files(stem)
            else:
                names = list(gdocs.doc_status(db, self.manuscript))
            at = gdocs.pushed_at(db, self.manuscript, names)
        except (audio.AudioError, OSError, KeyError, LookupError):
            at = None
        return {**self.doc, "at": at}

    def jobs(self) -> dict:
        with self._lock:
            every = [dict(j) for j in self._jobs]
        # A batch's paragraph ids stay here: a book's worth of them on
        # every poll is a lot of phone traffic for nothing it paints.
        view = [{k: v for k, v in j.items()
                 if not (j.get("batch") and k in ("ids", "ordinals"))} for j in every]
        # What runs and waits is found among all the jobs (a batch queues
        # more than RECENT_JOBS of them); only the past is cut short.
        return {"running": next((j for j in view if j["state"] == "running"), None),
                "queued": [j for j in view if j["state"] == "queued"],
                "recent": [j for j in view[-RECENT_JOBS:]
                           if j["state"] in ("done", "failed", "stopped")][-8:],
                "batch": narration.batch_view(every, self.batch)}

    def _hold(self, name: str, state: str, message: str,
              job: dict | None = None) -> str:
        """Remember a file whose tab was not pushed, and point its job at
        the Merge forms page."""
        with self._lock:
            self.held[name] = {"state": state, "message": message}
        if job is not None:
            self._set(job, held=True, link=self.forms_link())
        return message

    def _clear_hold(self, name: str) -> None:
        with self._lock:
            self.held.pop(name, None)

    # ---------------------------------------------------------- jobs

    def enqueue(self, kind: str, **params: Any) -> dict:
        """Queue a job and return it as the page will see it, with the
        cost it would spend (a plan, never a render) already on it."""
        root = self.root
        book = gen.load_book(root)
        job: dict[str, Any] = {"kind": kind, "state": "queued", "message": "",
                               "at": gen.now_stamp(), "characters": 0,
                               "stem": params.get("stem"), "done": 0, "of": 0}
        if kind in ("generate", "retake"):
            chapter = gen.load_chapter(root, book, params["stem"])
            spec = ",".join(params.get("ids") or []) or None
            plan = gen.plan(root, book, chapter, spec,
                            bool(params.get("remaining")), kind == "retake")
            if not plan["ids"]:
                raise ValueError("nothing to render: every named paragraph "
                                 "already has a take" if plan["skipped"]
                                 else "nothing to render")
            job.update(characters=plan["characters"], ids=plan["ids"],
                       of=len(plan["ids"]),
                       ordinals=[gen.ordinal_of(chapter, i) for i in plan["ids"]],
                       charactersDone=0, title=chapter.get("title", params["stem"]))
        elif kind in ("stitch", "push", "pull", "autopush"):
            chapter = gen.load_chapter(root, book, params["stem"])
            job["title"] = chapter.get("title", params["stem"])
            if kind == "autopush":
                job["file"] = params["file"]
        elif kind in ("refresh", "preview"):
            if params.get("stem"):
                gen.load_chapter(root, book, params["stem"])
            if kind == "preview":
                job["rebuild"] = bool(params.get("rebuild"))
        else:
            raise ValueError(f"unknown job kind {kind!r}")
        if params.get("batch"):
            job["batch"] = params["batch"]
        with self._lock:
            job["id"] = self._next_id
            self._next_id += 1
            self._jobs.append(job)
        if self.inline:
            self._run(job)
        else:
            self._queue.put(job)
        return dict(job)

    def _drain(self) -> None:
        while True:
            job = self._queue.get()
            self._run(job)

    AUTO_REFRESH_SECS = 15

    def wants_refresh(self) -> bool:
        """The free steps run on their own (ruling 11; the author, seeing
        the banner ask for a tap: "why not just pull the data"): true when
        a source is newer than the export and no refresh is queued or
        running."""
        try:
            stale = gen.export_staleness(self.manuscript)
        except (audio.AudioError, OSError):
            return False
        if not stale["stale"] or stale.get("reason") == "never exported":
            return False
        with self._lock:
            return not any(j["kind"] == "refresh" and j["state"] in ("queued", "running")
                           for j in self._jobs)

    def _watch_sources(self) -> None:
        import time
        while True:
            time.sleep(self.AUTO_REFRESH_SECS)
            try:
                if self.wants_refresh():
                    self.enqueue("refresh")
            except Exception:  # noqa: BLE001 — the watcher never dies
                traceback.print_exc()

    def _set(self, job: dict, **fields: Any) -> None:
        with self._lock:
            job.update(fields)

    def _run(self, job: dict) -> None:
        with self._lock:
            if job["state"] != "queued":       # stopped while it waited
                return
            job.update(state="running", startedAt=gen.now_stamp())
        self.running = job
        try:
            result = getattr(self, f"_job_{job['kind']}")(job)
            self._set(job, state="stopped" if job.get("stopped") else "done",
                      message=result, finishedAt=gen.now_stamp())
        except Exception as err:  # noqa: BLE001 — a job reports, the worker lives
            from .gdocs import DocChanged
            message = (str(err) if isinstance(err, DocChanged)
                       else f"{type(err).__name__}: {err}")
            self._set(job, state="failed", message=message,
                      finishedAt=gen.now_stamp())
            traceback.print_exc()
        finally:
            self.running = None

    # The jobs themselves. Each returns the one line the page shows.

    def _job_refresh(self, job: dict) -> str:
        """Export, then drop the previews nothing references — the free
        steps. Nothing is rendered here: a changed paragraph has a new id,
        and its preview renders when it is first played (the lazy listen,
        2026-10-18: "we could do it lazily if it's fast enough"). The Doc
        is not consulted (ruling 2026-09-26): reconcile in chat writes the
        pulled tab to disk, and the stale banner sees it."""
        parts: list[str] = []
        self._set(job, of=2, done=0, message="exporting")
        report = audio.export(self.db, self.manuscript)
        parts.append(f"export: {len(report['written'])} file(s) rewritten")
        if report["warnings"]:
            parts.append(f"{len(report['warnings'])} warning(s)")
        self._set(job, done=1, message="sweeping stale previews")
        root = self.root
        voice, rate = gen.preview_settings(self.manuscript)
        cleared = gen.check_preview_voice(root, voice, rate)
        swept = gen.sweep_previews(root, gen.load_book(root))
        if cleared:
            parts.append(f"{cleared} preview(s) cleared for the new voice {voice}")
        if swept:
            parts.append(f"{swept} stale preview(s) swept")
        self._set(job, done=2)
        if self.account is None:
            self._read_account()
        return " · ".join(parts)

    def _job_preview(self, job: dict) -> str:
        pv = gen.preview(self.manuscript, job.get("stem"), renderer=PREVIEW_RENDERER,
                         rebuild=bool(job.get("rebuild")),
                         progress=lambda m: self._set(job, message=m))
        return (f"{len(pv['rendered'])} preview(s) rendered · {pv['kept']} kept"
                + (f" · {pv['swept']} swept" if pv["swept"] else ""))

    def _job_generate(self, job: dict, retake: bool = False) -> str:
        def rendered(take: dict) -> None:
            self._set(job, done=job["done"] + 1,
                      charactersDone=job["charactersDone"] + take["characters"])
        ids = job["ids"]
        changed = 0
        if job.get("batch"):
            ids = narration.still_there(self, job)
            changed = len(job["ids"]) - len(ids)
            if not ids:
                return (f"nothing rendered or spent: all {changed} paragraph(s) changed "
                        "since you confirmed. Generate again for the new text")
        try:
            result = gen.generate(self.manuscript, job["stem"], spec=",".join(ids),
                                  retake=retake, client=self.client(),
                                  progress=lambda line: self._set(job, message=line),
                                  on_rendered=rendered,
                                  should_stop=lambda: bool(job.get("stop")))
        except Exception:
            self._read_account()     # what was finished before the failure is spent
            raise
        if result["account"]:
            self.account = {**result["account"], "at": gen.now_stamp()}
            self.account_read = time.monotonic()
        n = len(result["rendered"])
        skipped = len(result["skipped"])
        if result["stopped"]:
            self._set(job, stopped=True)
        return ((f"stopped after {n} of {len(ids)}: " if result["stopped"] else "")
                + f"{n} paragraph(s) {'re-rendered' if retake else 'rendered'} · "
                f"{result['characters']:,} characters spent"
                + (f" · {skipped} already had a take" if skipped else "")
                + (f" · {changed} changed since you confirmed and left out" if changed else ""))

    def _job_retake(self, job: dict) -> str:
        return self._job_generate(job, retake=True)

    def _job_stitch(self, job: dict) -> str:
        self._set(job, of=2, done=0)

        def progress(line: str) -> None:
            self._set(job, message=line, done=min(job["done"] + 1, 2))
        result = gen.stitch(self.manuscript, job["stem"], progress=progress)
        dur = result["durationSecs"]
        mins = f" · {int(dur // 60)}:{int(dur % 60):02d}" if dur else ""
        return f"stitched {result['segments']} segments → {result['rel']}{mins}"


    def _job_push(self, job: dict) -> str:
        """`authorlm doc push <chapter file>` from the page: each file of
        the chapter to its tab, never opening a consent browser ('doc
        auth' is the one doorway). The stamp push_doc leaves is what the
        "pushed <when>" line shows next. A file whose forms are all ruled
        is merged, which pushes it; one with a form still to rule is left
        alone and named (the author, 2026-12-27, with every form ruled:
        "push doesn't seem to work ... there are no forms to merge")."""
        from . import gdocs

        _chapter, names = self._chapter_files(job["stem"])
        _config, service, docs_service = self._doc_services()
        self._set(job, of=len(names), done=0)
        db = self._thread_db()
        urls: list[str] = []
        held = 0
        sent: list[str] = []
        said: list[str] = []
        for i, name in enumerate(names):
            line = self._push_forms(db, name, job)
            if line is not None:
                said.append(line)
                self._set(job, done=i + 1)
                continue
            if gdocs.unchanged_since_push(db, self.manuscript, name):
                self._set(job, done=i + 1)
                continue
            self._set(job, message=f"pushing {name}")
            sent.append(name)
            # Guarded: a tab edited since the last push is never
            # overwritten from the page; the job fails with "did not
            # push; doc has changed. pull first" and Pull is beside it.
            try:
                result = gdocs.push_doc(db, self.manuscript, name,
                                        service=service,
                                        docs_service=docs_service, guard=True)
            except gdocs.DocChanged:
                self._hold(name, "conflict", _moved_message(name), job)
                raise
            self._clear_hold(name)
            urls.append(result["url"])
            held += len(result.get("held") or [])
            self._set(job, done=i + 1)
        if not sent:
            return " · ".join(said) or ("nothing to push: the Doc has every "
                                        "file as it is")
        self.doc = {**self.doc, "state": "pushed from the page",
                    "detail": urls[-1] if urls else ""}
        return (f"pushed {', '.join(sent)} to the Doc"
                + (f" · {held} paragraph(s) held under open comments" if held else "")
                + "".join(f" · {line}" for line in said))

    def _push_forms(self, db: Any, name: str, job: dict) -> str | None:
        """Push's answer for a file with forms in its tab, or None when it
        has none and pushes as it is. The merge runs on Merge forms' own
        queue, so it never crosses one started there."""
        from . import forms_page

        forms_page.retire_superseded(db, self.manuscript, name,
                                     lambda: self._doc_services()[1:])
        wait = forms_page.waiting(db, self.manuscript, name)
        if not any(wait.values()):
            return None
        if wait["undecided"] or wait["others"]:
            return self._hold(name, "forms", _forms_message(name, wait), job)
        self._set(job, message=f"merging {_changes(wait['ruled'])} into {name}")
        if self.inline:
            config, service, docs_service = self._doc_services()
            result = forms_page.merge(db, self.manuscript, name, service,
                                      docs_service, config)
        else:
            ended = threading.Event()
            box: list[dict] = []
            forms_page.enqueue(
                (self.workspace, self.manuscript["name"]), name,
                forms_page.merge_call(self),
                after=lambda r: (box.append(r), ended.set()))
            ended.wait()
            result = box[0]
        if result.get("stopped") == "none":     # merged elsewhere meanwhile
            return None
        landed = not result.get("stopped")
        if landed:      # the cards show the merged words
            self.enqueue("refresh", stem=job["stem"])
        if not landed or not result.get("pushed"):
            why = "; ".join([result.get("message") or "the merge did not finish",
                             *(result.get("warnings") or [])[-1:]])
            return self._hold(name, "forms", f"did not push {name}: {why}", job)
        self._clear_hold(name)
        self.doc = {**self.doc, "state": "pushed from the page",
                    "detail": result.get("url") or ""}
        n = sum(result.get(k) or 0 for k in ("accepted", "modified", "declined"))
        return f"merged {_changes(n)} into {name} and pushed it"

    def _doc_services(self) -> tuple[dict, Any, Any]:
        """The config and the two Google services, never opening a
        consent browser ('doc auth' in the terminal is the one doorway)."""
        from . import gdocs, paths
        import tomllib

        paths.load_env()
        config: dict = {}
        toml_path = paths.config_path()
        if toml_path.exists():
            config = tomllib.loads(toml_path.read_text())
        return (config,
                gdocs.get_service(config, self.workspace, interactive=False),
                gdocs.get_docs_service(config, self.workspace, interactive=False))

    def _job_pull(self, job: dict) -> str:
        """`authorlm doc pull <chapter file>` from the page (2026-10-26):
        the chapter's tabs come down to disk, are collected, and the
        export is refreshed so the cards show the Doc's text. A file
        changed on both sides is left alone and named, as the CLI does."""
        from . import api, gdocs

        _chapter, names = self._chapter_files(job["stem"])
        config, service, docs_service = self._doc_services()
        self._set(job, of=len(names) + 1, done=0)
        db = self._thread_db()
        pulled: list[str] = []
        matched: list[str] = []
        conflicts: list[str] = []
        ahead: list[str] = []
        missing: list[str] = []
        for i, name in enumerate(names):
            self._set(job, message=f"pulling {name}")
            report = gdocs.pull_doc(db, self.manuscript, name, service=service,
                                    docs_service=docs_service)
            pulled += [r for r in report.get("changed", []) if r not in pulled]
            matched += [r for r in report.get("unchanged", []) if r not in matched]
            conflicts += report.get("conflicts", [])
            ahead += report.get("local_ahead", [])
            missing += report.get("missing", [])
            self._set(job, done=i + 1)
        if missing:
            # Never "the Doc matches the files" when a tab was not read
            # (2026-10-26: Google's export dropped the tab titles and the
            # page said all was well while nothing came down).
            raise LookupError(f"nothing pulled for {', '.join(missing)}: its "
                              "tab could not be found in the Doc's export. "
                              "If you renamed the tab, 'authorlm doc pull' "
                              "renames the chapter to match")
        if pulled:
            api.collect(db, self.manuscript, config, source="audiobook-pull")
        self._set(job, message="exporting")
        audio.export(db, self.manuscript)
        self._set(job, done=len(names) + 1)
        self.doc = {**self.doc, "state": "pulled from the page", "detail": ""}
        for name in pulled + matched:
            self._clear_hold(name)
        for name in conflicts:
            self._hold(name, "conflict", _moved_message(name), job)
        return pull_summary(pulled, matched, ahead, conflicts)

    def _job_autopush(self, job: dict) -> str:
        """The push after a saved edit (2026-11-12). The file goes up only
        when the Doc side has not moved since its last push or pull
        (unchanged or local_ahead); a tab edited in the Doc, or holding
        forms not yet merged, is left alone and named, with the Merge
        forms page to settle it. Asked per tab the cheap way first
        (gdocs.doc_side_state). `checkSecs` and `secs` on the job are how
        long the check and the whole job took. Ruled forms are not merged
        here: a save is not the author's word to merge, Push is."""
        from . import forms_page, gdocs

        started = time.monotonic()
        name = job["file"]
        db = self._thread_db()
        try:
            forms_page.retire_superseded(db, self.manuscript, name,
                                         lambda: self._doc_services()[1:])
            wait = forms_page.waiting(db, self.manuscript, name)
            if any(wait.values()):
                return self._hold(name, "forms", _forms_message(name, wait), job)
            _config, service, docs_service = self._doc_services()
            self._set(job, message=f"checking {name}'s tab")
            side = gdocs.doc_side_state(db, self.manuscript, name, service,
                                        docs_service)
            self._set(job, checkSecs=round(time.monotonic() - started, 3),
                      fast=side["fast"], docState=side["state"])
            if side["state"] == "unlinked":
                return f"{name} has no tab in the Doc yet: Push sends it"
            if side["state"] == "unchanged":
                self._clear_hold(name)
                return f"nothing to push: the Doc already has {name} as it is"
            if side["state"] in ("doc_ahead", "conflict"):
                return self._hold(name, side["state"], _moved_message(name), job)
            self._set(job, message=f"pushing {name}")
            try:
                result = gdocs.push_doc(db, self.manuscript, name,
                                        service=service,
                                        docs_service=docs_service, guard=True)
            except gdocs.DocChanged:
                # The Doc moved between the check and the push.
                return self._hold(name, "conflict", _moved_message(name), job)
            self._clear_hold(name)
            self.doc = {**self.doc, "state": "pushed from the page",
                        "detail": result.get("url", "")}
            held = len(result.get("held") or [])
            return (f"pushed {name}"
                    + (f" · {held} paragraph(s) held under open comments"
                       if held else ""))
        finally:
            self._set(job, secs=round(time.monotonic() - started, 3))


def _with_preview_voice(text: str, voice: str) -> str:
    """audiobook.toml with [preview] voice set, every other line as it was.
    A file without the line gets one (under [preview], or a new table)."""
    lines = text.splitlines(keepends=True)
    table = None
    for i, line in enumerate(lines):
        head = re.match(r"\s*\[([^\]]+)\]", line)
        if head:
            if table == "preview":
                lines.insert(i, f"voice = {json.dumps(voice)}\n")
                return "".join(lines)
            table = head.group(1).strip()
            continue
        if table == "preview" and re.match(r"\s*voice\s*=", line):
            lines[i] = re.sub(r'(=\s*)"[^"\n]*"', lambda m: m.group(1) + json.dumps(voice),
                              line, count=1)
            return "".join(lines)
    if table == "preview":
        return "".join(lines) + f"voice = {json.dumps(voice)}\n"
    sep = "" if not text or text.endswith("\n") else "\n"
    return text + sep + f"\n[preview]\nvoice = {json.dumps(voice)}\n"


def _moved_message(name: str) -> str:
    return (f"did not push {name}: its tab in the Doc was edited since the "
            "last push. Your edit is saved in the file. Settle the two "
            "versions on the Merge forms page.")


def _changes(n: int) -> str:
    return f"{n} change{'' if n == 1 else 's'}"


def _forms_message(name: str, wait: dict[str, int]) -> str:
    """Why a file with forms in its tab did not go up, and what to press."""
    if wait["undecided"]:
        return (f"did not push {name}: its tab has {_changes(wait['undecided'])} "
                "you have not decided on. Decide on the Merge forms page, then "
                "press Push.")
    if wait["others"]:
        return (f"did not push {name}: its tab has forms waiting that the "
                "Merge forms page does not rule. Settle them first, then push.")
    return (f"did not push {name} yet: {_changes(wait['ruled'])} you decided on "
            "will merge when you press Push.")


def pull_summary(pulled: list[str], matched: list[str], ahead: list[str],
                 conflicts: list[str]) -> str:
    """The Pull job's line. Each file is named under what happened to
    it, so a file left alone is never covered by "the Doc matches"
    (2026-11-12: "the Doc matches the files · changed on both sides,
    left alone: king-who-owned-the-rain.md" read as covering it)."""
    parts: list[str] = []
    if pulled:
        parts.append(f"pulled {', '.join(pulled)}")
    if matched:
        parts.append(f"the Doc matches {', '.join(matched)}")
    if ahead:
        parts.append(f"the file is ahead of the Doc, kept: {', '.join(ahead)} "
                     "(Push sends it)")
    if conflicts:
        parts.append(f"changed on both sides, left alone: {', '.join(conflicts)} "
                     "(settle it on the Merge forms page)")
    return " · ".join(parts) or "nothing new in the Doc"


def session(workspace: str | None, manuscript: str | None, db=None,
            inline: bool = False) -> Session:
    key = (workspace, manuscript or "*")
    if key not in _SESSIONS and manuscript:
        # The server's default session is keyed "*" when -m was left out;
        # the page then names that same manuscript, and it must find the
        # same session — one worker per manuscript, never two.
        for (w, _), s in _SESSIONS.items():
            if w == workspace and s.manuscript["name"] == manuscript:
                return s
    if key not in _SESSIONS:
        _SESSIONS[key] = Session(workspace, manuscript, db=db, inline=inline)
    return _SESSIONS[key]


def dispatch(method: str, params: dict[str, Any],
             workspace: str | None = None, db=None,
             inline: bool = False) -> dict[str, Any]:
    """`/api/audiobook`'s transport: one JSON method into the session."""
    if method not in METHODS:
        raise ValueError(f"unknown audiobook method {method!r} (one of "
                         f"{', '.join(METHODS)})")
    if method == "manuscripts":
        # A fresh connection: the session's belongs to the thread that
        # opened it, and the server answers each request on its own thread.
        # A comic series has no audio export, so no session: the page opens
        # it on its strip editor (`comics`).
        adb = db or api.open_db(workspace)
        try:
            current = session(workspace, params.get("manuscript"), db=db,
                              inline=inline).manuscript["name"]
        except (audio.AudioError, OSError, LookupError, ValueError):
            current = api.get_manuscript(adb, params.get("manuscript"))["name"]
        return {"current": current, "manuscripts": manuscripts(adb),
                "comics": comic_series(adb)}
    s = session(workspace, params.get("manuscript"), db=db, inline=inline)
    if method == "status":
        return s.status(params.get("stem"))
    if method == "jobs":
        return s.jobs()
    if method == "previewVoice":
        return s.set_preview_voice(str(params.get("voice") or ""))
    if method == "narration":
        return narration.chapters(s)
    if method == "narrationVoices":
        return narration.voices(s)
    if method == "generateChapters":
        return narration.generate(s, list(params.get("stems") or []),
                                  int(params.get("characters") or 0))
    if method == "joinChapters":
        return narration.join(s, list(params.get("stems") or []))
    if method == "stop":
        return narration.stop(s)
    if method in para_comments.METHODS:
        # A comment or question on a paragraph, answered by an agent
        # (para_comments.py); the turn runs on its own thread.
        return para_comments.dispatch(s, method, params)
    if method == "source":
        return s.source(params["stem"], params["id"])
    if method == "edit":
        return s.edit(params["stem"], params["id"], str(params.get("markdown") or ""))
    if method == "refresh":
        return s.enqueue("refresh", stem=params.get("stem"))
    if method == "preview":
        return s.enqueue("preview", stem=params.get("stem"),
                         rebuild=bool(params.get("rebuild")))
    if method == "generate":
        return s.enqueue("generate", stem=params["stem"],
                         ids=params.get("ids"), remaining=bool(params.get("remaining")))
    if method == "retake":
        return s.enqueue("retake", stem=params["stem"], ids=params.get("ids") or [])
    if method == "push":
        return s.enqueue("push", stem=params["stem"])
    if method == "pull":
        return s.enqueue("pull", stem=params["stem"])
    return s.enqueue("stitch", stem=params["stem"])


def manuscripts(db) -> list[str]:
    """The manuscripts the page's dropdown offers: those with an audio
    export (`audio export` writes it; one without has nothing to play),
    and every comic series (its strip editor)."""
    out = []
    comics = set(comic_series(db))
    for m in api.list_manuscripts(db):
        try:
            if m["name"] in comics or (audio.audio_dir(m) / audio.BOOK_FILENAME).exists():
                out.append(m["name"])
        except (audio.AudioError, OSError, KeyError, TypeError):
            continue
    return out


def comic_series(db) -> list[str]:
    """The manuscripts that are comic series (a `series.toml`, comic.py)."""
    from . import comic
    out = []
    for m in api.list_manuscripts(db):
        try:
            if comic.is_series(m["path"]):
                out.append(m["name"])
        except (OSError, KeyError, TypeError):
            continue
    return out


def audio_file_for(s: Session, path: str) -> Path | None:
    """Map a GET path to a file under `_audio/`, or None.
    `/preview/<stem>/<id>.mp3` (rendered now if missing),
    `/take/<stem>/<id>.mp3` (at the book's quality), `/stitched/<stem>.mp3`, and
    `/voice-sample/<cast key>.mp3` (ElevenLabs' own recording of the voice)."""
    root = s.root
    parts = path.strip("/").split("/")
    try:
        if parts[0] == "voice-sample" and len(parts) == 2 and parts[1].endswith(".mp3"):
            return narration.sample_file(s, unquote(parts[1][:-4]))
        if parts[0] == "preview" and len(parts) == 3 and parts[2].endswith(".mp3"):
            stem, sid = parts[1], parts[2][:-4]
            if not _is_id(sid):
                return None
            return gen.ensure_preview(s.manuscript, stem, sid,
                                      renderer=PREVIEW_RENDERER)
        book = gen.load_book(root)
        if parts[0] == "take" and len(parts) == 3 and parts[2].endswith(".mp3"):
            stem, sid = parts[1], parts[2][:-4]
            if not _is_id(sid):
                return None
            rel = gen.take_of(root, gen.load_state(root, stem), sid, book["quality"])
            return (root / rel) if rel else None
        if parts[0] == "stitched" and len(parts) == 2 and parts[1].endswith(".mp3"):
            stem = parts[1][:-4]
            rel = gen.load_state(root, stem)["stitched"].get(book["quality"])
            return (root / rel) if rel and (root / rel).exists() else None
    except (audio.AudioError, OSError, KeyError):
        return None
    return None


def _is_id(s: str) -> bool:
    return len(s) == 32 and all(c in "0123456789abcdef" for c in s)


__all__ = ["Session", "session", "dispatch", "app_html", "audio_file_for", "manuscripts",
           "METHODS", "CLIENT_FACTORY", "PREVIEW_RENDERER"]
