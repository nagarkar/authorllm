"""The Files page: a manuscript's folder, browsable, its audio playable.

Starts the audiobook server on a loopback port over a made-up manuscript
folder (the session lookup is replaced, so no database is needed) and
pins: a folder lists folders first and files in reading order and plays
each audio file in place; a file page plays audio and shows text; the
file itself comes with its type and honours byte ranges; nothing outside
the folder, no dot name and no unknown manuscript is reachable; and the
page's menu has the way in.

Run: python3 tests/test_files_page.py
"""

from __future__ import annotations

import http.server
import os
import sys
import tempfile
import threading
import types
import urllib.error
import urllib.request
from pathlib import Path

os.environ["AUTHORLM_CONFIG"] = "/nonexistent/authorlm-test/config.toml"
os.environ["AUTHORLM_ENV"] = "/nonexistent/authorlm-test/.env"
os.environ["AUTHORLM_CLIENT"] = "none"

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from authorlm import audiobook_server, files_page  # noqa: E402

NAME = "My Book"


def check(label: str, cond: bool, detail: object = "") -> None:
    print(f"  [{'ok' if cond else 'FAIL'}] {label}"
          + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        raise AssertionError(label)


def _folder() -> Path:
    base = Path(tempfile.mkdtemp())
    root = base / "book"
    (root / "_audio" / "short edition").mkdir(parents=True)
    (root / "_audio" / "short edition" / "10 End.mp3").write_bytes(b"0123456789")
    (root / "_audio" / "short edition" / "2 Prologue.mp3").write_bytes(b"abcdef")
    (root / "chapter.md").write_text("# One\n\n<b>not markup</b> é\n", encoding="utf-8")
    (root / ".secret").write_text("hidden")
    (base / "outside.txt").write_text("outside")
    os.symlink(base / "outside.txt", root / "link.txt")
    return root


def _get(url: str, headers: dict | None = None) -> tuple[int, dict, bytes]:
    req = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as err:
        return err.code, {}, b""


def test_files_page_over_the_server() -> None:
    root = _folder()

    def session(workspace, manuscript, **_):
        if manuscript not in (NAME, None):
            raise LookupError(manuscript)
        return types.SimpleNamespace(manuscript={"name": NAME, "path": str(root)})

    real = audiobook_server.audiobook.session
    audiobook_server.audiobook.session = session
    server = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0), audiobook_server.make_handler(None, None))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        status, head, body = _get(base + "/files/My%20Book/")
        text = body.decode()
        check("the manuscript's folder lists", status == 200
              and head["Content-Type"].startswith("text/html"), status)
        check("a folder comes before a file, and links to its own page",
              text.index("_audio") < text.index("chapter.md")
              and 'href="/files/My%20Book/_audio"' in text)
        check("dot names are left out", ".secret" not in text)
        check("the page wears the icon and links home",
              'href="/favicon.ico"' in text and 'href="/#My%20Book"' in text)

        status, _, body = _get(base + "/files/My%20Book/_audio/short%20edition")
        text = body.decode()
        check("files list in reading order (2 before 10)", status == 200
              and text.index("2 Prologue.mp3") < text.index("10 End.mp3"))
        check("each audio file plays in the listing",
              text.count("<audio") == 2
              and 'src="/raw/My%20Book/_audio/short%20edition/2%20Prologue.mp3"' in text)

        status, _, body = _get(base + "/files/My%20Book/chapter.md")
        text = body.decode()
        check("a text file shows as text, escaped", status == 200
              and "&lt;b&gt;not markup&lt;/b&gt; é" in text)

        raw = base + "/raw/My%20Book/_audio/short%20edition/10%20End.mp3"
        status, head, body = _get(raw)
        check("the file itself comes as audio", status == 200
              and head["Content-Type"] == "audio/mpeg" and body == b"0123456789")
        status, head, body = _get(raw, {"Range": "bytes=2-5"})
        check("a byte range is honoured, so a phone can seek", status == 206
              and body == b"2345" and head["Content-Range"] == "bytes 2-5/10")
        status, head, _ = _get(raw + "?download=1")
        check("download=1 makes it a file to keep",
              "attachment" in head.get("Content-Disposition", ""))
        status, head, _ = _get(base + "/raw/My%20Book/chapter.md")
        check("a Markdown file comes as UTF-8 text",
              head["Content-Type"] == "text/plain; charset=utf-8")

        (root / "page.html").write_text("<p>hi</p>")
        status, head, _ = _get(base + "/raw/My%20Book/page.html")
        check("an HTML file opens apart from the app (sandboxed)",
              head.get("Content-Security-Policy") == "sandbox allow-scripts")

        for bad in ("/files/My%20Book/..%2Foutside.txt", "/raw/My%20Book/../outside.txt",
                    "/raw/My%20Book/%2e%2e/outside.txt", "/raw/My%20Book/link.txt",
                    "/raw/My%20Book/.secret", "/files/My%20Book/missing",
                    "/raw/My%20Book/_audio", "/files/Other/", "/raw/Other/chapter.md"):
            status, _, _ = _get(base + bad)
            check(f"{bad} answers 404", status == 404, status)
    finally:
        audiobook_server.audiobook.session = real
        server.shutdown()
        server.server_close()


def test_a_folder_can_be_sorted_by_name_size_and_date() -> None:
    root = _folder()
    page = files_page.page(NAME, root, "_audio/short edition")
    for by in ("name", "size", "date"):
        check(f"the listing has a sort button for {by}", f'data-by="{by}"' in page)
    check("each row carries its size for the sort",
          'data-size="10"' in page and 'data-size="6"' in page, page)
    check("each row carries its reading-order place and date",
          page.count('data-name="') == 2 and page.count('data-date="') == 2)
    check("the choice is kept in browser storage", "localStorage" in page)
    top = files_page.page(NAME, root, "")
    check("folders are marked so they stay first",
          'data-dir="1"' in top and 'data-dir="0"' in top)
    empty = root / "empty"
    empty.mkdir()
    check("an empty folder has no sort buttons",
          "data-by=" not in files_page.page(NAME, root, "empty"))


def test_kinds() -> None:
    kinds = {"a.mp3": "audio", "a.m4b": "audio", "a.wav": "audio", "a.png": "image",
             "a.md": "text", "a.toml": "text", "a.html": "page", "a.epub": "other"}
    for name, want in kinds.items():
        check(f"{name} is {want}", files_page.kind_of(Path(name)) == want,
              files_page.kind_of(Path(name)))


def test_the_page_menu_has_the_way_in() -> None:
    app = (ROOT / "web" / "audiobook" / "src" / "App.tsx").read_text(encoding="utf-8")
    check("the page's menu links to the Files page for the open manuscript",
          "href={`/files/${encodeURIComponent(ms)}/`}" in app and "<b>Files</b>" in app)


def main() -> int:
    tests = [v for k, v in globals().items() if k.startswith("test_") and callable(v)]
    for test in tests:
        print(test.__name__)
        test()
    print(f"\n{len(tests)} test groups passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
