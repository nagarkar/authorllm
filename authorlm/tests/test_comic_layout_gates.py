"""Direct pins for comic layout write gates and layout-driven stale
exports (#729 review).

`test_comic.py` ages the strip `.md` after export. A balloon move writes
only `{stem}.comic.json`; publish must still refuse that stale export.
`save_layout` is the only writer of those boxes and must reject
out-of-range fractions so a bad editor payload cannot poison the file.

Hermetic: temp manuscript root, no network, no model.
Run: python3 tests/test_comic_layout_gates.py
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from authorlm import comic, comic_page, illus

PASSED = 0


def check(label: str, cond: bool, detail: object = "") -> None:
    global PASSED
    print(f"  [{'ok' if cond else 'FAIL'}] {label}"
          + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        raise AssertionError(label)
    PASSED += 1


def main() -> None:
    root = Path(tempfile.mkdtemp(prefix="comic-layout-"))
    stem = "0001"
    (root / f"{stem}.md").write_text("# strip\n", encoding="utf-8")
    illus_dir = root / illus.ILLUS_DIR
    illus_dir.mkdir(parents=True)
    row = illus_dir / f"{stem}-export-row.png"
    row.write_bytes(b"png")
    now = time.time()
    os.utime(row, (now, now))
    os.utime(root / f"{stem}.md", (now - 10, now - 10))

    print("save_layout fractions")
    try:
        comic.save_layout(root, stem, {
            "panels": {"k1": {"balloons": [{"n": 0, "x": 2.0, "y": 0.1,
                                            "w": 0.2, "h": 0.2}]}}})
        check("an out-of-range box fraction is refused", False)
    except ValueError as e:
        check("an out-of-range box fraction is refused",
              "fraction" in str(e), e)
    saved = comic.save_layout(root, stem, {
        "panels": {"k1": {"balloons": [{"n": 0, "x": 0.1, "y": 0.2,
                                        "w": 0.3, "h": 0.25}],
                          "sfx": []}}})
    check("an in-range layout writes the comic.json",
          saved["saved"] == f"{stem}{comic.LAYOUT_SUFFIX}"
          and comic.layout_path(root, stem).exists(), saved)
    data = json.loads(comic.layout_path(root, stem).read_text(encoding="utf-8"))
    check("the written layout keeps the box fractions",
          data["panels"]["k1"]["balloons"][0]["x"] == 0.1, data)

    print("exports_stale watches the layout file")
    check("fresh export with older layout is not stale",
          not comic_page.exports_stale(root, stem))
    later = now + 5
    os.utime(comic.layout_path(root, stem), (later, later))
    check("a layout edited after export makes the export stale",
          comic_page.exports_stale(root, stem))

    print(f"{PASSED} checks passed")


if __name__ == "__main__":
    try:
        main()
    except AssertionError:
        sys.exit(1)
