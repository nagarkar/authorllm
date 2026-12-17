"""A dead sound chain on the audiobook page is noticed and replaced
(web/audiobook/src/audioRevive.ts, audioGain.tsx).

Owner, 2026-12-17: "I can't hear anything on the author LM page when I click
preview ... The audio is running though, so it's playing, but it's not
producing sound." A reload brought the sound back; "When I was driving it
did not".

Every <audio> the page plays goes through one Web Audio context. When iPhone
Safari suspends it and will not resume it, the player runs in silence. These
checks pin, under node, the clock watch that decides it:
- a running context whose clock moves is left alone;
- a stopped clock is asked to resume, and after three samples is rebuilt;
- a clock that starts moving again in between clears the count;
- samples well under a second apart are not counted;
- a gap (a pause) starts the count over.
And, in the source, that every player on the page is made anew when the
context is rebuilt. Hermetic; the node checks are skipped when node is absent.
Run: python3 tests/test_audio_revive.py
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

WEB = Path(__file__).resolve().parents[1] / "web" / "audiobook" / "src"
PASSED = 0

HARNESS = r"""
const { ClockWatch } = await import(SRC);
const run = samples => { const w = new ClockWatch(); return samples.map(([t, c, s]) => w.sample(t, c, s)); };
console.log(JSON.stringify({
  alive: run([[0, 0, "running"], [1000, 1, "running"], [2000, 2, "running"], [3000, 3, "running"]]),
  frozen: run([[0, 5, "running"], [1000, 5, "running"], [2000, 5, "running"], [3000, 5, "running"]]),
  suspended: run([[0, 5, "suspended"], [1000, 5, "suspended"], [2000, 5, "suspended"], [3000, 5, "suspended"]]),
  interrupted: run([[0, 5, "interrupted"], [1000, 5, "interrupted"], [2000, 5, "interrupted"], [3000, 5, "interrupted"]]),
  recovers: run([[0, 5, "running"], [1000, 5, "suspended"], [2000, 6, "running"], [3000, 6, "running"], [4000, 6, "running"]]),
  tooSoon: run([[0, 0, "running"], [300, 0, "running"], [600, 0, "running"], [700, 0, "running"]]),
  gap: run([[0, 5, "running"], [1000, 5, "running"], [2000, 5, "running"], [9000, 5, "running"], [10000, 5, "running"]]),
  afterRebuild: run([[0, 5, "running"], [1000, 5, "running"], [2000, 5, "running"], [3000, 5, "running"], [4000, 0, "running"], [5000, 1, "running"]]),
}));
"""


def check(label: str, cond: bool, detail: object = "") -> None:
    global PASSED
    print(f"  [{'ok' if cond else 'FAIL'}] {label}"
          + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        raise AssertionError(label)
    PASSED += 1


def test_clock_watch() -> None:
    print("test_clock_watch")
    if not shutil.which("node"):
        print("  skipped: node is not installed")
        return
    script = "const SRC = " + json.dumps(str(WEB / "audioRevive.ts")) + ";\n" + HARNESS
    r = json.loads(subprocess.run(["node", "--experimental-strip-types", "--no-warnings",
                                   "--input-type=module", "-e", script],
                                  capture_output=True, text=True, check=True).stdout)
    check("a running context whose clock moves is left alone", set(r["alive"]) == {"ok"}, r["alive"])
    check("a clock stuck while 'running' is resumed, then rebuilt",
          r["frozen"] == ["ok", "resume", "resume", "rebuild"], r["frozen"])
    check("a suspended context is resumed, then rebuilt",
          r["suspended"] == ["ok", "resume", "resume", "rebuild"], r["suspended"])
    check("an interrupted context is resumed, then rebuilt",
          r["interrupted"] == ["ok", "resume", "resume", "rebuild"], r["interrupted"])
    check("a clock that moves again clears the count",
          "rebuild" not in r["recovers"] and r["recovers"][2] == "ok", r["recovers"])
    check("samples well under a second apart are not counted",
          r["tooSoon"] == ["ok", "wait", "wait", "wait"], r["tooSoon"])
    check("a gap (a pause) starts the count over", "rebuild" not in r["gap"], r["gap"])
    check("after a rebuild the new context starts clean", r["afterRebuild"][4:] == ["ok", "ok"], r["afterRebuild"])


def test_every_player_is_made_anew() -> None:
    """An element once routed stays tied to its context: each <audio> must
    be keyed on the epoch, or it stays silent after the rebuild."""
    print("test_every_player_is_made_anew")
    for f in sorted(WEB.glob("*.tsx")):
        for m in re.finditer(r"<audio\s[^>]*>", f.read_text()):
            check(f"{f.name}: {m.group(0)[:50]}… is keyed on the audio epoch",
                  "key={audioEpoch}" in m.group(0))
    gain = (WEB / "audioGain.tsx").read_text()
    check("the page watches its clock while a player plays", 'setInterval(watchClock' in gain)
    check("a tap resumes a stopped context", '"pointerdown"' in gain and '"touchend"' in gain)
    app = (WEB / "App.tsx").read_text()
    check("the clip that was playing starts again after a rebuild",
          "audioEpoch === 0" in app and "start(clip.source, sec" in app)


if __name__ == "__main__":
    test_clock_watch()
    test_every_player_is_made_anew()
    print(f"\n{PASSED} checks passed")
