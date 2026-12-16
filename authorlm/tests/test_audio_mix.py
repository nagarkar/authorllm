"""The audiobook page's sound mixes with other apps' (web/audiobook/src/audioMix.ts).

Owner, 2026-12-15: "We had previously implemented a feature that would
allow me to listen to the authorlm audio on the page, but have Youtube
video/music going on in the background. That is no longer working."

The page sets the iPhone audio session to "ambient" at load, so Listen plays
alongside YouTube. The workflow chime (ping.ts) set it to "playback" on the
page's first tap and left it there, so the next play stopped YouTube. These
checks pin, under node with a fake `navigator.audioSession`:
- the page starts as "ambient", and a first tap leaves it "ambient";
- the chime holds "playback" only for its own length, then goes back;
- two chimes close together still end on "ambient";
- a browser without the API is left alone.
Hermetic; skipped when node is absent.
Run: python3 tests/test_audio_mix.py
"""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

WEB = Path(__file__).resolve().parents[1] / "web" / "audiobook" / "src"
PASSED = 0

HARNESS = r"""
let timers = []; let clock = 0;
globalThis.window = {
  setTimeout: (f, ms) => { const t = { f, at: clock + ms, id: timers.length + 1 }; timers.push(t); return t.id; },
  clearTimeout: id => { timers = timers.filter(t => t.id !== id); } };
const advance = ms => { clock += ms; const due = timers.filter(t => t.at <= clock); timers = timers.filter(t => t.at > clock); due.forEach(t => t.f()); };
const session = { type: "auto" };
Object.defineProperty(globalThis, "navigator", { value: { audioSession: session }, configurable: true });
const M = await import(SRC);
const out = {};
M.mixWithOtherAudio(); out.atLoad = session.type;
M.playbackFor(1000); out.duringChime = session.type;
advance(999); out.justBeforeEnd = session.type;
advance(1); out.afterChime = session.type;
M.playbackFor(1000); advance(500); M.playbackFor(1000); advance(600); out.overlapMid = session.type;
advance(400); out.overlapEnd = session.type;
Object.defineProperty(globalThis, "navigator", { value: {}, configurable: true });
let threw = false; try { M.mixWithOtherAudio(); M.playbackFor(1000); advance(2000); } catch { threw = true; }
out.noApiThrew = threw;
console.log(JSON.stringify(out));
"""


def check(label: str, cond: bool, detail: object = "") -> None:
    global PASSED
    print(f"  [{'ok' if cond else 'FAIL'}] {label}"
          + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        raise AssertionError(label)
    PASSED += 1


def test_session_type() -> None:
    print("test_session_type")
    if not shutil.which("node"):
        print("  skipped: node is not installed")
        return
    script = "const SRC = " + json.dumps(str(WEB / "audioMix.ts")) + ";\n" + HARNESS
    r = json.loads(subprocess.run(["node", "--experimental-strip-types", "--no-warnings",
                                   "--input-type=module", "-e", script],
                                  capture_output=True, text=True, check=True).stdout)
    check("the page starts as ambient, so Listen mixes with YouTube", r["atLoad"] == "ambient", r)
    check("the chime plays as playback, past the silent switch",
          r["duringChime"] == "playback" and r["justBeforeEnd"] == "playback", r)
    check("after the chime the page is ambient again", r["afterChime"] == "ambient", r)
    check("two chimes close together end on ambient, not playback",
          r["overlapMid"] == "playback" and r["overlapEnd"] == "ambient", r)
    check("a browser without the Audio Session API is left alone", r["noApiThrew"] is False, r)


def test_only_the_chime_asks_for_playback() -> None:
    """The regression: ping.ts set "playback" from its first-tap unlock."""
    print("test_only_the_chime_asks_for_playback")
    main = (WEB / "main.tsx").read_text()
    check("the page sets ambient at load", "mixWithOtherAudio();" in main)
    offenders = [p.name for p in WEB.glob("*.ts*")
                 if p.name != "audioMix.ts" and "audioSession" in p.read_text()]
    check("no file but audioMix.ts touches the audio session", offenders == [], offenders)
    ping = (WEB / "ping.ts").read_text()
    unlock = ping[ping.index('addEventListener("pointerdown"'):].split("\n", 1)[0]
    audio_fn = ping[ping.index("function audio()"):ping.index("function chime")]
    check("the first tap only unlocks sound; it leaves the session type alone",
          "playback" not in unlock and "playback" not in audio_fn, unlock)
    check("the chime holds playback for its own length", "playbackFor(CHIME_MS)" in ping)


def main() -> None:
    test_session_type()
    test_only_the_chime_asks_for_playback()
    print(f"{PASSED} checks passed")


if __name__ == "__main__":
    main()
