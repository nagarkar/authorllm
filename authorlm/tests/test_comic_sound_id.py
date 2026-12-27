"""Direct pins for Short sound identity (`comic_voices.sound_id`).

A Short is stale when voices, music, dialogue model, spoken words, or
line order change — even when the exported frames are unchanged. A silent
regression here re-uploads an old video or bills ElevenLabs again for the
same strip. Also pins `sound_mode` rejecting unknown values.

Hermetic: temp root + in-memory panels, no ffmpeg, no network.
Run: python3 tests/test_comic_sound_id.py
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from authorlm import comic, comic_voices

PASSED = 0


def check(label: str, cond: bool, detail: object = "") -> None:
    global PASSED
    print(f"  [{'ok' if cond else 'FAIL'}] {label}"
          + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        raise AssertionError(label)
    PASSED += 1


def _panel(lines: list[tuple[str, str, str]]) -> comic.Panel:
    """lines: (kind, speaker, text)."""
    return comic.Panel(
        index=0, tag_line=1,
        slot={"prompt": "A kitchen.", "cast": ["ann", "bob"]},
        embed="art.png",
        lines=[comic.Line(n=i, kind=k, speaker=s, text=t, lineno=i + 2)
               for i, (k, s, t) in enumerate(lines)],
    )


def _data(lines) -> dict:
    return {"panels": [_panel(lines)], "hidden": (), "exchange": None, "strip": {}}


def _series(**youtube) -> dict:
    return {"names": {"Ann": "ann", "Bob": "bob"},
            "youtube": {"sound": "voices", **youtube}}


def test_sound_mode() -> None:
    check("default is voices+music",
          comic_voices.sound_mode({"youtube": {}}) == "voices+music")
    check("an explicit mode is kept",
          comic_voices.sound_mode({"youtube": {"sound": "music"}}) == "music")
    try:
        comic_voices.sound_mode({"youtube": {"sound": "loud"}})
        check("unknown mode raises", False)
    except ValueError as e:
        check("unknown mode names the bad value", "loud" in str(e), e)


def test_sound_id_tracks_words_and_order() -> None:
    root = Path(tempfile.mkdtemp(prefix="sound-id-"))
    (root / comic.CAST_FILE).write_text(
        "# Cast\n\n## Ann\n\n[Illustration: Ann. | cast-id: ann]\n",
        encoding="utf-8")
    series = _series()
    a = comic_voices.sound_id(
        root, series, _data([("speech", "Ann", "The kettle is cold."),
                             ("speech", "Bob", "Then warm it.")]), 1)
    b = comic_voices.sound_id(
        root, series, _data([("speech", "Ann", "The kettle is cold."),
                             ("speech", "Bob", "Then warm it.")]), 1)
    check("identical strips share a sound id", a == b and len(a) == 10, a)

    swapped = comic_voices.sound_id(
        root, series, _data([("speech", "Bob", "Then warm it."),
                             ("speech", "Ann", "The kettle is cold.")]), 1)
    check("swapping line order changes the id without new pictures",
          swapped != a, (a, swapped))

    reworded = comic_voices.sound_id(
        root, series, _data([("speech", "Ann", "The kettle went cold."),
                             ("speech", "Bob", "Then warm it.")]), 1)
    check("new words change the id", reworded != a, (a, reworded))

    silent = comic_voices.sound_id(
        root, _series(sound="silent"),
        _data([("speech", "Ann", "The kettle is cold.")]), 1)
    check("silent mode has an empty sound id", silent == "")

    with_model = comic_voices.sound_id(
        root, _series(dialogue_model="eleven_v3"),
        _data([("speech", "Ann", "The kettle is cold."),
               ("speech", "Bob", "Then warm it.")]), 1)
    check("dialogue_model is part of the identity", with_model != a,
          (a, with_model))


def main() -> None:
    for t in (test_sound_mode, test_sound_id_tracks_words_and_order):
        print(f"{t.__name__}:")
        t()
    print(f"ALL CHECKS PASSED ({PASSED})")


if __name__ == "__main__":
    try:
        main()
    except AssertionError:
        sys.exit(1)
