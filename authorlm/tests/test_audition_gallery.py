"""The audition gallery page (`audio.append_gallery`): it is rebuilt after
every audition however many clips came before. The page shows the newest
clips first and leaves out the oldest once they no longer fit the artifact
limit, saying how many; the spec file keeps them all (#676).

Hermetic: a scratch folder, no network, no model.
Run: python3 tests/test_audition_gallery.py
"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

import test_passes  # noqa: E402,F401  (pins config/.env away from the real ones)

from authorlm import audio  # noqa: E402
from test_export_docx_format import check  # noqa: E402


def clip(folder: Path, name: str, size: int) -> dict:
    path = folder / f"{name}.mp3"
    path.write_bytes(b"\0" * size)
    return {"path": str(path), "caption": f"caption {name}"}


def main() -> int:
    tmp = Path(tempfile.mkdtemp())
    try:
        clips = tmp / audio.AUDIO_DIR / audio.AUDITIONS_DIR / "clips"
        clips.mkdir(parents=True)

        print("a few clips")
        page = audio.append_gallery(tmp, "Auditions", [clip(clips, "a", 1000)])
        page = audio.append_gallery(tmp, "Auditions", [clip(clips, "b", 1000)])
        html = page.read_text()
        check("both are on the page, the newest first",
              html.index("caption b") < html.index("caption a"), html[-400:])
        check("nothing is said to be left out", "not on this page" not in html)

        print("more than a page holds")
        for name in "cdefg":
            page = audio.append_gallery(
                tmp, "Auditions", [clip(clips, name, 3_000_000)])
        html = page.read_text()
        check("the page is rebuilt and stays under the artifact limit",
              len(html) < 15_000_000, len(html))
        check("it has the newest clips, newest first",
              html.index("caption g") < html.index("caption f")
              < html.index("caption e"))
        check("the oldest are left out and counted",
              "caption a" not in html and "caption c" not in html
              and "4 older clip(s) are not on this page" in html, html[:600])
        spec = json.loads((clips.parent / "gallery_spec.json").read_text())
        check("the record keeps every clip, oldest first",
              [Path(i["path"]).stem for i in spec["images"]] == list("abcdefg"))

        print("one clip larger than the page")
        shown, left = audio.gallery_page_entries(
            [clip(clips, "x", 10), clip(clips, "huge", 20)], budget=5)
        check("the newest clip is always shown",
              [Path(i["path"]).stem for i in shown] == ["huge"] and left == 1)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("ALL PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
