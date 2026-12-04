"""The Browse view's listening place and the stuck-clip guard.

Owner, 2026-12-01: "The transcript page occasionally freezes when I play
an audio, showing the loading sign ... When I refresh, it doesn't pick up
what it was doing". These checks pin:
- the clip being listened to round-trips through the URL hash, and the
  time in it, the open edit and its cursor through browser storage
  (`web/audiobook/src/listenPlace.ts`, run under node with a fake browser);
- a clip that does not start, stalls, or fails calls the page back once
  instead of spinning, and a paused clip is never "stuck";
- a preview render that hangs (`say` waiting on a wedged speech service)
  fails after `PREVIEW_TIMEOUT_SECS` and frees its paragraph's lock, so the
  next ask renders it afresh (`generation.ensure_preview`).
Hermetic: fake `say` and `ffmpeg` scripts in a temporary folder; the node
part is skipped when node is absent.
Run: python3 tests/test_listen_place.py
"""
from __future__ import annotations

import json
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
SRC = ROOT / "web" / "audiobook" / "src" / "listenPlace.ts"
PASSED = 0

HARNESS = r"""
const store = new Map();
globalThis.localStorage = { getItem: k => store.has(k) ? store.get(k) : null,
  setItem: (k, v) => store.set(k, String(v)), removeItem: k => store.delete(k) };
let timers = []; let clock = 0;
globalThis.window = {
  setTimeout: (f, ms) => { const t = { f, at: clock + ms, id: timers.length + 1 }; timers.push(t); return t.id; },
  clearTimeout: id => { timers = timers.filter(t => t.id !== id); } };
const advance = ms => { clock += ms; const due = timers.filter(t => t.at <= clock); timers = timers.filter(t => t.at > clock); due.forEach(t => t.f()); };
class FakeAudio { constructor() { this.l = {}; this.paused = false; this.readyState = 0; this.currentTime = 0; this.error = null; }
  addEventListener(k, f) { (this.l[k] ||= []).push(f); }
  removeEventListener(k, f) { this.l[k] = (this.l[k] || []).filter(g => g !== f); }
  emit(k) { (this.l[k] || []).slice().forEach(f => f()); } }
const P = await import(SRC);
const id = "0123456789abcdef0123456789abcdef";
const out = {};
out.parsedClip = P.parseChapterHash(`essay-one/take:${id}`);
out.parsedBare = P.parseChapterHash("essay-one");
out.parsedBadId = P.parseChapterHash("essay-one/take:nothex");
out.hash = P.chapterHash("essay-one", { source: "preview", id });
P.saveTime("SMSTTD", "essay-one", { source: "preview", id }, 73.46);
out.timeSame = P.loadTime("SMSTTD", "essay-one", { source: "preview", id });
out.timeOtherSource = P.loadTime("SMSTTD", "essay-one", { source: "take", id });
out.timeOtherChapter = P.loadTime("SMSTTD", "essay-two", { source: "preview", id });
P.saveTime("SMSTTD", "essay-one", { source: "preview", id }, 0);
out.timeAfterEnd = P.loadTime("SMSTTD", "essay-one", { source: "preview", id });
P.saveTime("SMSTTD", "essay-one", { source: "take", id }, 12, "/take/a.mp3?at=1");
out.timeSameRecording = P.loadTime("SMSTTD", "essay-one", { source: "take", id }, "/take/a.mp3?at=1");
out.timeAfterRetake = P.loadTime("SMSTTD", "essay-one", { source: "take", id }, "/take/a.mp3?at=2");
P.saveDraft("SMSTTD", "essay-one", { id, text: "Hello world", caret: 5 });
out.draft = P.loadDraft("SMSTTD", "essay-one");
P.saveDraft("SMSTTD", "essay-one", { id, text: "Hi", caret: 99 });
out.draftClamped = P.loadDraft("SMSTTD", "essay-one").caret;
P.saveDraft("SMSTTD", "essay-one", null);
out.draftCleared = P.loadDraft("SMSTTD", "essay-one");
out.keys = [...store.keys()].sort();
store.set("authorlm.listenAt.SMSTTD.broken", "{not json");
out.brokenTime = P.loadTime("SMSTTD", "broken", { source: "preview", id });
// Seek waits for the clip's length.
let a = new FakeAudio(); P.seekWhenReady(a, 42); out.seekBefore = a.currentTime;
a.readyState = 1; a.emit("loadedmetadata"); out.seekAfter = a.currentTime;
a = new FakeAudio(); P.seekWhenReady(a, 42); P.seekWhenReady(a, 0);
a.readyState = 1; a.emit("loadedmetadata"); out.staleSeek = a.currentTime;
a = new FakeAudio(); P.seekWhenReady(a, 42); P.seekWhenReady(a, 7);
a.readyState = 1; a.emit("loadedmetadata"); out.newerSeek = a.currentTime;
// The watchdog.
const run = (steps) => { const el = new FakeAudio(); const why = []; const cancel = P.watchLoad(el, w => why.push(w), 1000); steps(el, cancel); return why; };
out.neverStarts = run(() => advance(1001));
out.starts = run(el => { advance(500); el.emit("playing"); advance(5000); });
out.stallsMidPlay = run(el => { el.emit("playing"); advance(3000); el.emit("waiting"); advance(1001); });
out.pausedWhileLoading = run(el => { el.paused = true; el.emit("pause"); advance(5000); el.emit("waiting"); advance(5000); });
out.fails = run(el => { el.error = { message: "MEDIA_ERR_SRC_NOT_SUPPORTED" }; el.emit("error"); el.emit("error"); advance(5000); });
out.cancelled = run((el, cancel) => { cancel(); advance(5000); el.emit("error"); });
out.retry1 = P.retryUrl("/preview/a/b.mp3?m=SMSTTD", 1);
out.retry2 = P.retryUrl("/take/a/b.mp3", 2);
process.stdout.write(JSON.stringify(out));
"""


def check(label: str, cond: bool, detail: object = "") -> None:
    global PASSED
    if not cond:
        print(f"  [FAIL] {label} — {detail}")
        raise AssertionError(label)
    PASSED += 1
    print(f"  [ok] {label}")


def test_place_and_watchdog() -> None:
    print("test_place_and_watchdog")
    if not shutil.which("node"):
        print("  skipped: node is not installed")
        return
    script = "const SRC = " + json.dumps(str(SRC)) + ";\n" + HARNESS
    r = json.loads(subprocess.run(["node", "--experimental-strip-types", "--no-warnings",
                                   "--input-type=module", "-e", script],
                                  capture_output=True, text=True, check=True).stdout)
    cid = "0123456789abcdef0123456789abcdef"
    check("the hash names the chapter and the clip",
          r["parsedClip"] == {"stem": "essay-one", "clip": {"source": "take", "id": cid}}, r["parsedClip"])
    check("a bare chapter hash has no clip", r["parsedBare"] == {"stem": "essay-one", "clip": None})
    check("a malformed clip is read as no clip, never a broken chapter",
          r["parsedBadId"]["clip"] is None, r["parsedBadId"])
    check("the page writes the hash it reads", r["hash"] == f"essay-one/preview:{cid}", r["hash"])
    check("the time in the clip comes back", abs(r["timeSame"] - 73.5) < 0.01, r["timeSame"])
    check("the time belongs to one clip: another source or chapter starts at 0",
          r["timeOtherSource"] == 0 and r["timeOtherChapter"] == 0)
    check("a clip heard to the end starts from the top next time", r["timeAfterEnd"] == 0)
    check("a retake starts from the top, the same recording where it was",
          r["timeSameRecording"] == 12 and r["timeAfterRetake"] == 0,
          (r["timeSameRecording"], r["timeAfterRetake"]))
    check("an open edit's text and cursor come back",
          r["draft"] == {"id": cid, "text": "Hello world", "caret": 5}, r["draft"])
    check("a cursor past the text is kept inside it", r["draftClamped"] == 2, r["draftClamped"])
    check("Save or Cancel clears the edit", r["draftCleared"] is None)
    check("the storage keys are the ones the code comment names",
          r["keys"] == ["authorlm.listenAt.SMSTTD.essay-one"], r["keys"])
    check("a damaged stored value reads as nothing", r["brokenTime"] == 0)
    check("a seek waits until the clip's length is known",
          r["seekBefore"] == 0 and r["seekAfter"] == 42, (r["seekBefore"], r["seekAfter"]))
    check("a seek left waiting by the last clip never lands on the next",
          r["staleSeek"] == 0 and r["newerSeek"] == 7, (r["staleSeek"], r["newerSeek"]))
    check("a clip that never starts is reported once", r["neverStarts"] == ["no sound after 1 s"], r["neverStarts"])
    check("a clip that starts is not reported", r["starts"] == [], r["starts"])
    check("a clip that stalls mid-play is reported", len(r["stallsMidPlay"]) == 1, r["stallsMidPlay"])
    check("a clip the listener paused is never reported", r["pausedWhileLoading"] == [], r["pausedWhileLoading"])
    check("a clip that fails is reported once, with the reason",
          r["fails"] == ["MEDIA_ERR_SRC_NOT_SUPPORTED"], r["fails"])
    check("a cancelled watch reports nothing", r["cancelled"] == [], r["cancelled"])
    check("a retry asks past the cache and keeps the manuscript",
          r["retry1"] == "/preview/a/b.mp3?m=SMSTTD&retry=1" and r["retry2"] == "/take/a/b.mp3?retry=2",
          (r["retry1"], r["retry2"]))


def _script(folder: Path, name: str, body: str) -> str:
    path = folder / name
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return str(path)


def test_hung_preview_render_times_out() -> None:
    print("test_hung_preview_render_times_out")
    from authorlm import generation as gen
    from authorlm.audio import AudioError
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        hung = _script(folder, "say-hung", "sleep 30\n")
        # The last argument after -o is the AIFF: write a non-silent one.
        good = _script(folder, "say-good",
                       'while [ $# -gt 0 ]; do if [ "$1" = "-o" ]; then out="$2"; fi; shift; done\n'
                       'head -c 20000 /dev/zero > "$out"\n')
        ffmpeg = _script(folder, "ffmpeg", 'for a; do last="$a"; done\ncp /dev/null "$last"\n')
        root = folder / "_audio"
        speech = {"id": "a" * 32, "text": "A paragraph."}
        saved = gen.PREVIEW_TIMEOUT_SECS
        gen.PREVIEW_TIMEOUT_SECS = 1
        try:
            began = time.monotonic()
            try:
                gen.render_preview(root, speech, "Daniel", 180, say=hung, ffmpeg=ffmpeg)
                failed = ""
            except AudioError as err:
                failed = str(err)
            took = time.monotonic() - began
        finally:
            gen.PREVIEW_TIMEOUT_SECS = saved
        check("a hung say fails instead of waiting forever", "did not finish in 1 s" in failed, failed)
        check("it fails at the timeout, not after the hang", took < 10, round(took, 1))
        out = gen.render_preview(root, speech, "Daniel", 180, say=good, ffmpeg=ffmpeg)
        check("the next render of the same paragraph runs afresh", out.exists(), out)
        check("the server's preview timeout stays well above a long paragraph's render",
              15 <= gen.PREVIEW_TIMEOUT_SECS <= 60, gen.PREVIEW_TIMEOUT_SECS)


def test_page_wiring() -> None:
    print("test_page_wiring")
    app = (SRC.parent / "App.tsx").read_text()
    check("the hash carries the clip being listened to", "chapterHash(stem, now)" in app)
    check("every play of the player arms the watchdog", "onPlay={onAudioPlay}" in app and "watchLoad(el" in app)
    check("the time is kept as it plays and when paused",
          "onTimeUpdate={() => keepTime(false)}" in app and "keepTime(true)" in app)
    check("a reload puts the clip back without playing it", "autoplay: false" in app)
    check("a stuck clip says so and offers Retry", "did not load" in app and ">Retry</button>" in app)


def main() -> None:
    test_place_and_watchdog()
    test_hung_preview_render_times_out()
    test_page_wiring()
    print(f"{PASSED} checks passed")


if __name__ == "__main__":
    main()
