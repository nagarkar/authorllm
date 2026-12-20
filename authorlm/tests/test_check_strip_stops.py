"""Direct pins for `comic.check_strip` publish stops (#729).

`test_comic.py` already exercises the strip-editor CUJ (handle stop, cast
warns, verbatim, no-art). This file pins the remaining gates that hold a
ship back: email and phone-like numbers on a line and in the post, an
empty strip at final, and a Prophet name that warns without stopping.

Hermetic: in-memory strip dicts, a tiny cast file, no network, no model.
Run: python3 tests/test_check_strip_stops.py
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from authorlm import comic

PASSED = 0


def check(label: str, cond: bool, detail: object = "") -> None:
    global PASSED
    print(f"  [{'ok' if cond else 'FAIL'}] {label}"
          + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        raise AssertionError(label)
    PASSED += 1


def _panel(index: int, text: str, *, speaker: str = "HERDSMAN",
           embed: str | None = "art.png", prompt: str = "A herdsman.") -> comic.Panel:
    return comic.Panel(
        index=index, tag_line=1,
        slot={"prompt": prompt, "cast": ["herdsman"]},
        embed=embed,
        lines=[comic.Line(n=0, kind="speech", speaker=speaker, text=text, lineno=2)],
    )


def _data(panels=None, post=None) -> dict:
    return {"panels": panels or [], "post": post, "exchange": None, "strip": {}}


def _series() -> dict:
    return {"format": {"min_panels": 1, "max_panels": 5, "max_words_per_panel": 35},
            "names": {}}


def main() -> None:
    root = Path(tempfile.mkdtemp(prefix="strip-stops-"))
    (root / comic.CAST_FILE).write_text(
        "# Cast\n\n## Herdsman\n\n[Illustration: A herdsman. | cast-id: herdsman]\n",
        encoding="utf-8")
    series = _series()

    print("identifiers on a line stop the export")
    email = comic.check_strip(root, _data([_panel(0, "write name@ex.com now")]), series)
    check("an email address is a stop",
          any(f["level"] == "stop" and "email" in f["text"] for f in email), email)
    phone = comic.check_strip(
        root, _data([_panel(0, "call +1 415 555 0100 tonight")]), series)
    check("a phone-like number is a stop",
          any(f["level"] == "stop" and "phone-like" in f["text"] for f in phone), phone)

    print("identifiers in the post stop the export")
    post = comic.check_strip(
        root, _data([_panel(0, "Hello.")],
                    post={"body": "Reach me at name@ex.com", "start": 1, "end": 1}),
        series)
    check("a post email is a stop on the post",
          any(f["level"] == "stop" and f["where"] == "post" and "email" in f["text"]
              for f in post), post)

    print("final empty strip and Prophet name")
    empty = comic.check_strip(root, _data([]), series, final=True)
    check("final with no panels stops: no [Strip] block yet",
          any(f["level"] == "stop" and "no [Strip] block yet" in f["text"]
              for f in empty), empty)
    prophet = comic.check_strip(
        root, _data([_panel(0, "The Prophet would disagree.")]), series)
    check("naming the Prophet warns and does not stop",
          any(f["level"] == "warn" and "Prophet" in f["text"] for f in prophet)
          and not any(f["level"] == "stop" for f in prophet), prophet)

    print(f"{PASSED} checks passed")


if __name__ == "__main__":
    try:
        main()
    except AssertionError:
        sys.exit(1)
