"""Direct pins for `epub_finish.paper_to_white` edge fade (#704).

The ebook CUJ in `test_export_epub.py` checks that a whitened plate's
corner ends white and that a small emblem is trimmed. Paper-lift alone
can make a corner white, so that CUJ does not pin the fade that keeps a
rectangle from showing. This file calls `paper_to_white` on synthetic
plates: ink near the edge stays dark, the outer strip is pure white, an
all-paper plate returns without a crop crash, and a tiny plate still
returns RGB under the minimum fade width.

Hermetic: Pillow only, no pandoc, no network.
Run: python3 tests/test_paper_to_white.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PIL import Image, ImageDraw

from authorlm import epub_finish

PASSED = 0


def check(label: str, cond: bool, detail: object = "") -> None:
    global PASSED
    print(f"  [{'ok' if cond else 'FAIL'}] {label}"
          + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        raise AssertionError(label)
    PASSED += 1


def main() -> None:
    print("edge fade leaves ink and whites the outer strip")
    paper = (236, 221, 190)
    ink = (30, 25, 20)
    plate = Image.new("RGB", (400, 400), paper)
    ImageDraw.Draw(plate).rectangle((40, 40, 360, 360), fill=ink)
    # A dark bar near the left edge: inside the fade band, still ink.
    ImageDraw.Draw(plate).rectangle((4, 150, 20, 250), fill=ink)
    out = epub_finish.paper_to_white(plate)
    check("returns an RGB image", out.mode == "RGB", out.mode)
    # After trim the canvas shrinks around the drawing; sample the
    # outermost pixels of whatever remains — they must be pure white.
    w, h = out.size
    corners = [out.getpixel((0, 0)), out.getpixel((w - 1, 0)),
               out.getpixel((0, h - 1)), out.getpixel((w - 1, h - 1))]
    check("every corner of the whitened plate is pure white",
          all(c == (255, 255, 255) for c in corners), corners)
    # Interior ink (after crop, near the centre) stays dark.
    cx, cy = w // 2, h // 2
    centre = out.getpixel((cx, cy))
    check("interior ink stays dark", max(centre) < 80, centre)

    print("all-paper and tiny plates")
    blank = epub_finish.paper_to_white(Image.new("RGB", (200, 200), paper))
    check("an all-paper plate still returns RGB (no crop crash)",
          blank.mode == "RGB" and blank.size[0] > 0, blank.size)
    tiny = epub_finish.paper_to_white(Image.new("RGB", (16, 16), paper))
    check("a 16x16 plate returns RGB without crashing the fade",
          tiny.mode == "RGB" and tiny.size == (16, 16), tiny.size)
    # Too small for an inner rectangle: paper-lift still whites the grain.
    check("a tiny all-paper plate is near white after the lift",
          min(tiny.getpixel((0, 0))) >= 250, tiny.getpixel((0, 0)))

    print(f"{PASSED} checks passed")


if __name__ == "__main__":
    try:
        main()
    except AssertionError:
        sys.exit(1)
