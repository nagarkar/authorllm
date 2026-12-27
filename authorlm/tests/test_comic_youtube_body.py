"""Direct pins for YouTube Short metadata helpers (`comic_youtube`).

`seconds_for` sets per-frame hold times; `short_body` and `community_text`
build the upload title/description and the Community kit. Truncation,
empty-page joins, privacy defaults, or a silent change to the minimum
hold ship the wrong video metadata or an unreadable Short.

Hermetic: pure dicts and temp PNG bytes, no network, no ffmpeg.
Run: python3 tests/test_comic_youtube_body.py
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from authorlm import comic_youtube as yt

PASSED = 0


def check(label: str, cond: bool, detail: object = "") -> None:
    global PASSED
    print(f"  [{'ok' if cond else 'FAIL'}] {label}"
          + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        raise AssertionError(label)
    PASSED += 1


def test_seconds_for() -> None:
    check("a short balloon still holds 3.5 s", yt.seconds_for(0) == 3.5)
    check("one word stays at the floor", yt.seconds_for(1) == 3.5)
    check("longer copy adds 0.4 s per word past the base",
          yt.seconds_for(10) == round(2.0 + 0.4 * 10, 1) == 6.0)


def test_export_id() -> None:
    root = Path(tempfile.mkdtemp(prefix="yt-export-"))
    a, b = root / "a.png", root / "b.png"
    a.write_bytes(b"one")
    b.write_bytes(b"two")
    first = yt.export_id([a, b])
    check("export_id is a 16-char hex digest",
          len(first) == 16 and all(c in "0123456789abcdef" for c in first), first)
    check("the same bytes give the same id", yt.export_id([a, b]) == first)
    a.write_bytes(b"changed")
    check("changed bytes give a new id", yt.export_id([a, b]) != first)


def test_short_body() -> None:
    series = {
        "series": {"title": "The Exchange"},
        "youtube": {
            "hashtags": ["faith", "", "comic"],
            "category": "22",
            "privacy": "unlisted",
            "synthetic_media": False,
        },
    }
    long_title = "A" * 80
    body = yt.short_body(series, long_title, 12, "  A post.  ",
                         "https://example.com/strip")
    head = body["snippet"]["title"]
    check("title joins strip, series and number, capped at 100",
          head.startswith(long_title) and head.endswith("#12") and len(head) <= 100,
          head)
    desc = body["snippet"]["description"]
    check("description carries the post, the page link and #Shorts tags",
          "A post." in desc
          and "The full strip: https://example.com/strip" in desc
          and desc.rstrip().endswith("#Shorts faith comic")
          and "  " not in desc.split("#Shorts", 1)[-1],  # empty hashtag dropped
          desc)
    check("privacy and synthetic flag come from series.toml",
          body["status"]["privacyStatus"] == "unlisted"
          and body["status"]["containsSyntheticMedia"] is False
          and body["status"]["selfDeclaredMadeForKids"] is False)
    check("category defaults stay stringified",
          body["snippet"]["categoryId"] == "22")

    bare = yt.short_body({"series": {"title": "X"}, "youtube": {}},
                         "Hi", 1, "", "")
    check("defaults: public, synthetic True, category 23, still has #Shorts",
          bare["status"]["privacyStatus"] == "public"
          and bare["status"]["containsSyntheticMedia"] is True
          and bare["snippet"]["categoryId"] == "23"
          and bare["snippet"]["description"].strip() == "#Shorts",
          bare)


def test_community_text() -> None:
    check("post and page join with a blank line",
          yt.community_text(" Hello. ", "https://ex/p")
          == "Hello.\n\nThe full strip: https://ex/p")
    check("an empty page leaves only the post",
          yt.community_text("Only this.", "") == "Only this.")
    check("an empty post leaves only the page line",
          yt.community_text("  ", "https://ex/p")
          == "The full strip: https://ex/p")
    check("both empty yields an empty kit",
          yt.community_text("", "") == "")


def main() -> None:
    for t in (test_seconds_for, test_export_id, test_short_body,
              test_community_text):
        print(f"{t.__name__}:")
        t()
    print(f"ALL CHECKS PASSED ({PASSED})")


if __name__ == "__main__":
    try:
        main()
    except AssertionError:
        sys.exit(1)
