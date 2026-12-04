"""The audiobook page's Narration view (authorlm/narration.py), hermetic.

The owner generates a book's paid narration from the phone (2026-12-04: "I
don't think I could generate the entire book at a time"; "I at least need
to know which voices will be used and be able to look at their samples").
These checks pin:
- which voices read what, what ElevenLabs says of each, and that a sample
  is a free download sent without the key;
- several chapters on one queue: the totals, the confirm that never spends
  more than it showed or more than the account has, a failed chapter that
  loses nothing, a stop between two paragraphs, and that running it again
  pays only for what is missing;
- the joined files, played and downloaded.

ElevenLabs is a stub: every request it gets is counted, and any request it
does not know fails the test.

Run: python3 tests/test_narration.py
"""

from __future__ import annotations

import json
import io
import os
import shutil
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

# test_audio pins the config, .env and client away from the real ones on
# import, and owns the audiobook fixture.
import test_audio as ta  # noqa: E402
from test_audio import _book_copy, _mp3, _workspace, check  # noqa: E402

from authorlm import audio, audiobook, audiobook_server, narration  # noqa: E402
from authorlm import generation as gen  # noqa: E402

NARRATOR = "pNInz6obpgDQGcFmaJgB"
JULIAN = "3MTvEr8xCMCC2mL9ujrI"


class FakeElevenLabs:
    """ElevenLabs over the client's `opener`: voices, samples, balance,
    speech. `gate` holds a speech request until the test lets it go."""

    def __init__(self, limit: int = 1_000_000, take: bytes = b"MP3") -> None:
        self.limit = limit
        self.used = 0
        self.take = take
        self.gone: set[str] = set()
        self.down = False
        self.fail_text = ""
        self.spoken: list[str] = []
        self.keys: list[tuple[str, bool]] = []
        self.gate: threading.Semaphore | None = None
        self.asked = threading.Semaphore(0)

    def __call__(self, req, timeout=0):
        url = req.full_url
        self.keys.append((url, bool(req.get_header("Xi-api-key"))))
        if self.down:
            raise urllib.error.URLError("no route")
        if url.startswith("https://samples.test/"):
            return ta._Resp(b"SAMPLE-" + url.rsplit("/", 1)[1].encode(), {})
        if "/text-to-speech/" in url:
            text = json.loads(req.data)["text"]
            self.asked.release()
            if self.gate:
                assert self.gate.acquire(timeout=20)
            if self.fail_text and self.fail_text in text:
                raise urllib.error.HTTPError(url, 500, "no", {}, io.BytesIO(b"the model fell over"))
            self.spoken.append(text)
            self.used += len(text)
            return ta._Resp(self.take, {"request-id": f"r{len(self.spoken)}"})
        if "/user/subscription" in url:
            return self._json({"character_count": self.used, "character_limit": self.limit})
        if "/pronunciation-dictionaries" in url:
            return self._json({"pronunciation_dictionaries": [
                {"id": "d1", "name": "Scratch", "latest_version_id": "v1"}]})
        if "/voices/" in url:
            vid = url.rsplit("/", 1)[1]
            if vid in self.gone:
                raise urllib.error.HTTPError(url, 400, "no", {}, io.BytesIO(
                    b'{"detail":{"code":"voice_not_found"}}'))
            return self._json({"voice_id": vid, "name": f"Name of {vid}", "category": "professional",
                               "preview_url": f"https://samples.test/{vid}.mp3",
                               "high_quality_base_model_ids":
                               ["eleven_v4"] if vid == JULIAN else ["eleven_multilingual_v2"]})
        raise AssertionError(f"unexpected {req.get_method()} {url}")

    @staticmethod
    def _json(data: dict):
        return ta._Resp(json.dumps(data).encode(), {})


class Book:
    """The fixture book in a workspace of its own, with no takes."""

    def __init__(self, fake: FakeElevenLabs, inline: bool = False) -> None:
        self.fake = fake
        self.path = _book_copy()
        shutil.rmtree(self.path / "_audio" / "state", ignore_errors=True)
        shutil.rmtree(self.path / "_audio" / "audio", ignore_errors=True)
        self.ws, _ = _workspace(self.path)
        audiobook.CLIENT_FACTORY = lambda: audio.ElevenLabs("k", opener=fake)
        audiobook._SESSIONS.clear()
        self.s = audiobook.session(str(self.ws), "Scratch", inline=inline)
        audio.export(self.s.db, self.s.manuscript, resolve_dictionary=False)

    def call(self, method: str, **params):
        return audiobook.dispatch(method, {"manuscript": "Scratch", **params},
                                  workspace=str(self.ws))

    def row(self, stem: str) -> dict:
        return next(c for c in self.call("narration")["chapters"] if c["stem"] == stem)

    def need(self, *stems: str) -> int:
        return sum(self.row(s)["charactersLeft"] for s in stems)

    def settle(self) -> dict:
        until = time.monotonic() + 30
        while time.monotonic() < until:
            jobs = self.call("jobs")
            if not jobs["running"] and not jobs["queued"]:
                return jobs
            time.sleep(0.02)
        raise AssertionError("the queue did not settle")

    def close(self) -> None:
        audiobook.CLIENT_FACTORY = None
        audiobook._SESSIONS.clear()
        shutil.rmtree(self.ws, ignore_errors=True)
        shutil.rmtree(self.path, ignore_errors=True)


def _said(run) -> str:
    try:
        run()
    except (ValueError, audio.AudioError) as err:
        return str(err)
    return ""


def check_voices() -> None:
    fake = FakeElevenLabs()
    book = Book(fake)
    try:
        # Two chapters of a part, and one beside it.
        toc = book.path / "toc.toml"
        toc.write_text(toc.read_text(encoding="utf-8").replace(
            'file = "kindness.md"', 'file = "kindness.md"\nparent = "sermons.md"'), encoding="utf-8")
        chapters = book.call("narration")["chapters"]
        by = {c["stem"]: c for c in chapters}
        check("a part names the chapters nested under it",
              by["sermons"]["under"] == ["kindness"] and by["kindness"]["depth"] == 1
              and by["kindness"]["under"] == [], by["sermons"])
        check("each chapter says what is left",
              all(c["left"] == c["total"] > 0 and c["charactersLeft"] > 0 for c in chapters))
        check("the voices' shares add up to the chapter's",
              all(sum(v["left"] for v in c["voices"].values()) == c["left"]
                  and sum(v["charactersLeft"] for v in c["voices"].values()) == c["charactersLeft"]
                  for c in chapters))
        check("polling the chapters asks ElevenLabs nothing", fake.keys == [], fake.keys)

        got = book.call("narrationVoices")
        rows = {v["key"]: v for v in got["voices"]}
        used = {k for c in chapters for k in c["voices"]}
        check("every cast row the book uses is listed, and no other", set(rows) == used, rows.keys())
        check("a row carries its name, note and what is sent",
              rows["narrator"]["voiceName"] == "Adam Stone"
              and rows["narrator"]["note"] == "The default for every essay and heading"
              and rows["narrator"]["settings"][0]["model"] == "eleven_multilingual_v2"
              and rows["narrator"]["settings"][0]["stability"] == 0.6, rows["narrator"])
        check("an available voice says so, with its free sample",
              rows["narrator"]["state"] == "ok" and rows["narrator"]["detail"] == ""
              and rows["narrator"]["sampleUrl"] == "/voice-sample/narrator.mp3?m=Scratch")
        check("a voice not tuned for the book's model says so",
              "eleven_multilingual_v2" in rows["the_dead"]["detail"], rows["the_dead"])
        check("the free Mac voice comes beside the paid ones", got["preview"]["current"] != "")
        check("the balance comes with them", got["account"]["remaining"] == 1_000_000)
        check("no recording yet, so none is offered from the book",
              all(v["fromBook"] is None for v in rows.values()))
        asked = len(fake.keys)
        book.call("narrationVoices")
        check("opening it again asks nothing new", len(fake.keys) == asked)

        path = audiobook.audio_file_for(book.s, "/voice-sample/narrator.mp3")
        check("the sample is ElevenLabs' own recording",
              path.read_bytes() == f"SAMPLE-{NARRATOR}.mp3".encode())
        check("the manuscript's folder does not hold it", book.path not in path.parents)
        audiobook.audio_file_for(book.s, "/voice-sample/narrator.mp3")
        samples = [k for k in fake.keys if "samples.test" in k[0]]
        check("it is downloaded once, without the key",
              samples == [(f"https://samples.test/{NARRATOR}.mp3", False)], samples)
        check("a role the cast does not have has no sample",
              audiobook.audio_file_for(book.s, "/voice-sample/nobody.mp3") is None)
        check("nothing was spoken", fake.spoken == [])

        book.call("generateChapters", stems=["kindness"], characters=book.need("kindness"))
        book.settle()
        take = {v["key"]: v for v in book.call("narrationVoices")["voices"]}["narrator"]["fromBook"]
        check("a recording of this book is offered once there is one",
              take["stem"] == "kindness"
              and audiobook.audio_file_for(book.s, take["url"].split("?")[0]) is not None, take)

        book.s.voices_seen.clear()
        fake.gone.add(JULIAN)
        rows = {v["key"]: v for v in book.call("narrationVoices")["voices"]}
        check("a voice the account lost is said to be gone, the others not",
              rows["the_dead"]["state"] == "gone" and rows["narrator"]["state"] == "ok"
              and rows["the_dead"]["sampleUrl"] is None)
        before = len(fake.spoken)
        stem = next(c["stem"] for c in chapters if "the_dead" in c["voices"])
        said = _said(lambda: book.call("generateChapters", stems=[stem], characters=10**6))
        check("chapters that need it are not queued, and the voice is named",
              "can no longer reach the voice Julian" in said and "nothing was queued" in said
              and len(fake.spoken) == before, said)
        book.s.voices_seen.clear()
        fake.down = True
        rows = {v["key"]: v for v in book.call("narrationVoices")["voices"]}
        check("with no connection a voice is unknown, never gone",
              {v["state"] for v in rows.values()} == {"unknown"}
              and "unreachable" in rows["narrator"]["detail"], rows["narrator"])
        said = _said(lambda: book.call("generateChapters", stems=[stem], characters=10**6))
        check("and nothing is queued", "nothing was queued" in said and len(fake.spoken) == before, said)
    finally:
        book.close()


def check_budget() -> None:
    fake = FakeElevenLabs()
    book = Book(fake)
    try:
        stems = ["sermons", "kindness"]
        need = book.need(*stems)
        fake.limit = need - 1
        said = _said(lambda: book.call("generateChapters", stems=stems, characters=need))
        check("one character too many queues nothing",
              f"need {need:,} characters" in said and f"has {need - 1:,} left" in said
              and book.call("jobs")["queued"] == [] and book.call("jobs")["batch"] is None, said)
        fake.limit = 10**6
        said = _said(lambda: book.call("generateChapters", stems=stems, characters=need - 1))
        check("more than was confirmed queues nothing", "more than the" in said and "confirm" in said, said)
        old = time.time() - 60
        for p in [book.s.root / "audiobook.json", *(book.s.root / "chapters").glob("*.json")]:
            os.utime(p, (old, old))
        os.utime(book.path / "kindness.md", None)
        said = _said(lambda: book.call("generateChapters", stems=stems, characters=need))
        check("a manuscript newer than its export queues nothing",
              "exported again" in said and fake.spoken == [], said)
        audio.export(book.s.db, book.s.manuscript, resolve_dictionary=False)
        said = _said(lambda: book.call("generateChapters", stems=["nope"], characters=1))
        check("an unknown chapter is named", "no chapter 'nope'" in said, said)

        # What already waits counts against the balance.
        fake.limit = need
        fake.gate = threading.Semaphore(0)
        book.call("generateChapters", stems=["sermons"], characters=need)
        assert fake.asked.acquire(timeout=10)
        fake.limit = need - 1
        said = _said(lambda: book.call("generateChapters", stems=["kindness"], characters=need))
        check("characters already queued count against the balance", "already queued" in said, said)
        fake.limit = need
        again = book.call("generateChapters", stems=["sermons"], characters=need)
        check("the same tap sent twice is one batch", len(again["batch"]["jobs"]) == 1, again["batch"])
        more = book.call("generateChapters", stems=["kindness"], characters=need)
        check("a chapter added while it runs joins the batch",
              [j["stem"] for j in more["batch"]["jobs"]] == stems and more["batch"]["id"] == again["batch"]["id"])
        check("a poll carries no paragraph ids of a batch",
              "ids" not in more["running"] and "ids" not in more["queued"][0])
        for _ in range(200):
            fake.gate.release()
        done = book.settle()["batch"]
        check("the batch spent exactly what was confirmed",
              done["active"] is False and fake.used == need == done["charactersDone"] == done["characters"]
              and done["done"] == done["paragraphs"], done)
        check("no paragraph was spoken twice", len(set(fake.spoken)) == len(fake.spoken))
        said = _said(lambda: book.call("generateChapters", stems=stems, characters=need))
        check("a finished book has nothing to generate", "nothing to generate" in said and fake.used == need, said)
    finally:
        book.close()


def check_failure_and_again() -> None:
    fake = FakeElevenLabs()
    book = Book(fake)
    try:
        stems = [c["stem"] for c in book.call("narration")["chapters"]]
        need = book.need(*stems)
        sermons = [s["text"] for s in gen.speech_of(gen.load_chapter(
            book.s.root, gen.load_book(book.s.root), "sermons"))]
        fake.fail_text = sermons[2]
        book.call("generateChapters", stems=stems, characters=need)
        batch = book.settle()["batch"]
        states = {j["stem"]: j["state"] for j in batch["jobs"]}
        bad = next(j for j in batch["jobs"] if j["stem"] == "sermons")
        check("one chapter fails and every other is finished",
              states.pop("sermons") == "failed" and set(states.values()) == {"done"}, states)
        check("the failed one says what it finished", bad["done"] == 2 and "fell over" in bad["message"], bad)
        check("its finished paragraphs are kept", book.row("sermons")["total"] - book.row("sermons")["left"] == 2)
        spent = fake.used
        check("the balance is read again", book.s.account["used"] == spent)
        fake.fail_text = ""
        rest = book.need(*stems)
        check("what is left is what was not finished", rest == need - spent)
        book.call("generateChapters", stems=stems, characters=rest)
        check("generating again pays only for the rest",
              book.settle()["batch"]["jobs"][0]["stem"] == "sermons" and fake.used == need
              and len(set(fake.spoken)) == len(fake.spoken))
    finally:
        book.close()


def check_stop() -> None:
    fake = FakeElevenLabs()
    fake.gate = threading.Semaphore(0)
    book = Book(fake)
    try:
        stems = ["sermons", "kindness"]
        need = book.need(*stems)
        book.call("generateChapters", stems=stems, characters=need)
        fake.gate.release()                       # the first paragraph is finished,
        assert fake.asked.acquire(timeout=10)
        assert fake.asked.acquire(timeout=10)     # the second is being read
        jobs = book.call("stop")
        check("stop withdraws what waits and marks what runs",
              jobs["queued"] == [] and jobs["batch"]["stopping"] is True and jobs["batch"]["active"] is True)
        for _ in range(50):
            fake.gate.release()
        batch = book.settle()["batch"]
        check("the paragraph being read is finished and kept, and no other starts",
              len(fake.spoken) == 2 and [j["state"] for j in batch["jobs"]] == ["stopped", "stopped"]
              and batch["jobs"][0]["done"] == 2 and "nothing spent" in batch["jobs"][1]["message"], batch)
        check("both are on disk", book.row("sermons")["total"] - book.row("sermons")["left"] == 2)
        rest = book.need(*stems)
        check("what is left is the rest", rest == need - fake.used)
        book.call("generateChapters", stems=stems, characters=rest)
        check("it goes on from there, paying for the rest only",
              book.settle()["batch"]["active"] is False and fake.used == need
              and len(set(fake.spoken)) == len(fake.spoken))
    finally:
        book.close()


def check_edit_while_waiting() -> None:
    """A paragraph edited while its chapter waits is not paid for in its
    old words, nor in new words nobody confirmed."""
    fake = FakeElevenLabs()
    fake.gate = threading.Semaphore(0)
    book = Book(fake)
    try:
        need = book.need("sermons", "kindness")
        book.call("generateChapters", stems=["sermons", "kindness"], characters=need)
        assert fake.asked.acquire(timeout=10)
        path = book.path / "kindness.md"
        text = path.read_text(encoding="utf-8")
        chapter = gen.load_chapter(book.s.root, gen.load_book(book.s.root), "kindness")
        old = gen.speech_of(chapter)[-1]["text"]
        words = " ".join(old.split()[:3])
        assert words in text, old
        past = time.time() - 60
        for p in [book.s.root / "audiobook.json", *(book.s.root / "chapters").glob("*.json")]:
            os.utime(p, (past, past))
        path.write_text(text.replace(words, "Edited words. " + words), encoding="utf-8")
        for _ in range(200):
            fake.gate.release()
        job = next(j for j in book.settle()["batch"]["jobs"] if j["stem"] == "kindness")
        check("the edited paragraph is left out and said",
              job["state"] == "done" and "1 changed since you confirmed" in job["message"], job)
        check("neither its old words nor its new ones were spoken",
              old not in fake.spoken and not any("Edited words" in t for t in fake.spoken))
        check("it waits as one paragraph left", book.row("kindness")["left"] == 1)
    finally:
        book.close()


def check_join_and_files() -> None:
    if not gen.find_tool("ffmpeg"):
        print("SKIP: joining chapters (no ffmpeg on this machine)")
        return
    tmp = Path(tempfile.mkdtemp(prefix="authorlm-narration-"))
    _mp3(tmp / "t.mp3")
    fake = FakeElevenLabs(take=(tmp / "t.mp3").read_bytes())
    book = Book(fake)
    server = ThreadingHTTPServer(("127.0.0.1", 0), audiobook_server.make_handler(str(book.ws), "Scratch"))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        said = _said(lambda: book.call("joinChapters", stems=["kindness"]))
        check("a chapter with paragraphs left is not joined", "nothing to join" in said, said)
        stems = ["_opening-credits", "kindness"]
        book.call("generateChapters", stems=stems, characters=book.need(*stems))
        book.settle()
        spent = fake.used
        book.call("joinChapters", stems=[*stems, "sermons"])
        batch = book.settle()["batch"]
        check("one tap joins every chosen chapter that is complete",
              [(j["stem"], j["state"]) for j in batch["jobs"]] == [(s, "done") for s in stems]
              and fake.used == spent, batch)
        row = book.row("kindness")
        with urllib.request.urlopen(base + row["joinedUrl"]) as resp:
            played = resp.read()
            check("the joined file plays", resp.headers["Content-Type"] == "audio/mpeg"
                  and resp.headers["Content-Disposition"] is None and len(played) > 1000)
        with urllib.request.urlopen(base + row["joinedUrl"] + "&download=1") as resp:
            check("and downloads under a name that says what it is",
                  resp.headers["Content-Disposition"] == 'attachment; filename="Scratch-kindness.mp3"'
                  and resp.read() == played, resp.headers["Content-Disposition"])
        with urllib.request.urlopen(f"{base}/voice-sample/narrator.mp3?m=Scratch") as resp:
            check("the server hands the phone the voice's sample", resp.read().startswith(b"SAMPLE-"))
        check("Browse's chapter plays the same joined file",
              book.call("status", stem="kindness")["chapter"]["stitchedUrl"] == row["joinedUrl"])
        said = _said(lambda: book.call("joinChapters", stems=stems))
        check("a chapter joined as it stands is not joined again", "nothing to join" in said, said)
    finally:
        server.shutdown()
        server.server_close()
        book.close()
        shutil.rmtree(tmp, ignore_errors=True)


def check_long_queue() -> None:
    """More jobs than the page keeps of the past: what runs is still seen."""
    fake = FakeElevenLabs()
    book = Book(fake, inline=True)
    try:
        with book.s._lock:
            for i in range(60):
                book.s._jobs.append({"id": i, "kind": "generate", "stem": f"c{i}", "title": "", "batch": 1,
                                     "state": "running" if i == 0 else "queued", "message": "", "ids": [],
                                     "done": 0, "of": 1, "characters": 1})
            book.s.batch = 1
        jobs = book.s.jobs()
        check("a long batch shows its running job and all that wait",
              jobs["running"]["stem"] == "c0" and len(jobs["queued"]) == 59
              and len(jobs["batch"]["jobs"]) == 60)
    finally:
        book.close()


def check_page() -> None:
    """The page's wiring, read from its source (no browser here)."""
    src = Path(__file__).resolve().parents[1] / "web" / "audiobook" / "src"
    app = (src / "App.tsx").read_text(encoding="utf-8")
    page = (src / "Narration.tsx").read_text(encoding="utf-8")
    check("the open tab is in the URL", '"narration:voices" : "narration"' in app)
    for key in ("narrationPick", "narrationScope", "narrationPlay", "narrationScroll"):
        check(f"{key} is kept in the browser", page.count(f"authorlm.{key}.${{manuscript}}") == 1)
    check("the confirm sends the number it shows",
          "stems: todo.map(c => c.stem), characters }" in page and "Yes, spend ${fmt(characters)} characters" in page)


def main() -> None:
    ta._assert_offline()
    # Samples are kept in the temporary folder: one of this run's own.
    tempfile.tempdir = own = tempfile.mkdtemp(prefix="authorlm-narration-tmp-")
    try:
        _checks()
    finally:
        tempfile.tempdir = None
        shutil.rmtree(own, ignore_errors=True)
    print(f"All {ta.PASSED} checks passed.")


def _checks() -> None:
    for run in (check_voices, check_budget, check_failure_and_again, check_stop,
                check_edit_while_waiting, check_join_and_files, check_long_queue, check_page):
        print(run.__name__)
        run()


if __name__ == "__main__":
    main()
