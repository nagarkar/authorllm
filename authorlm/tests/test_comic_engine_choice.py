"""Direct pins for comic series engine routing (#724).

`comic_page.engine_choice` / `review_engine_choice` read `[engine]` and
`[review]` from series.toml, else fall back to the comment engine. A wrong
override bills the wrong model or reviews with the same context as the draft.

Hermetic: a scratch series.toml and a stubbed comment engine, no network.
Run: python3 tests/test_comic_engine_choice.py
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from authorlm import comic, comic_page, para_comments as pc

PASSED = 0


def check(label: str, cond: bool, detail: object = "") -> None:
    global PASSED
    print(f"  [{'ok' if cond else 'FAIL'}] {label}"
          + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        raise AssertionError(label)
    PASSED += 1


def main() -> None:
    root = Path(tempfile.mkdtemp(prefix="comic-engine-"))
    ms = {"path": str(root), "name": "Herdsman", "id": 1}
    real = pc.engine_choice
    pc.engine_choice = lambda config=None: ("claude-headless", "default-model")
    try:
        print("series [engine] and [review] override the comment engine")
        (root / comic.SERIES_FILE).write_text(
            '[engine]\nname = "openai-api"\nmodel = "gpt-test"\n\n'
            '[review]\nname = "claude-headless"\nmodel = "opus"\n',
            encoding="utf-8")
        check("drafting uses the series engine and model",
              comic_page.engine_choice(ms) == ("openai-api", "gpt-test"))
        check("review uses its own engine, not the draft one",
              comic_page.review_engine_choice(ms) == ("claude-headless", "opus"))

        print("name alone, and no series override")
        (root / comic.SERIES_FILE).write_text(
            '[engine]\nname = "openai-api"\n', encoding="utf-8")
        check("a series engine name without a model clears the fallback model",
              comic_page.engine_choice(ms) == ("openai-api", ""))
        (root / comic.SERIES_FILE).write_text("", encoding="utf-8")
        check("with no series engine, drafting falls back to the comment engine",
              comic_page.engine_choice(ms) == ("claude-headless", "default-model"))
        check("with no [review], the review falls back to the drafting choice",
              comic_page.review_engine_choice(ms)
              == ("claude-headless", "default-model"))
    finally:
        pc.engine_choice = real

    print(f"{PASSED} checks passed")


if __name__ == "__main__":
    try:
        main()
    except AssertionError:
        sys.exit(1)
