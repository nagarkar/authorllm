"""Dependency-free local HTTP shell for the audiobook page.

`authorlm audio serve -m <manuscript>` serves `audiobook_dist/index.html`
on a loopback port and opens it in the browser; the page posts to
`/api/audiobook`, which is `audiobook.dispatch` (and `/api/workbench`,
which is `workbench.dispatch` — the pronunciation workbench is a mode of
the same page — and `/api/devedit`, `devedit.dispatch`, the developmental
edit's review mode, and `/api/forms`, `forms_page.dispatch`, the Merge
forms mode, `/api/runs`, `runs_page.dispatch`, the Filters and lenses
mode, `/api/style`, `style_page.dispatch`, the Style laws mode, and
`/api/workflow`, `workflow_page.dispatch`, the Workflows mode, and
`/api/boards`, `boards.dispatch`, the Boards mode, and `/api/comic`,
`comic_page.dispatch`, the Strip editor mode), and streams audio from
`/preview/<stem>/<id>.mp3` (rendered on the request when missing — the
lazy listen), `/take/<stem>/<id>.mp3`, `/stitched/<stem>.mp3` (with
`&download=1` a file to keep) and `/voice-sample/<cast key>.mp3`
(ElevenLabs' free recording of a narration voice)
with HTTP ranges honoured so a phone can seek, and the brand icons
(`branding.py`). `/files/<manuscript>/<path>` and `/raw/<manuscript>/<path>`
are the Files page (`files_page.py`): the manuscript's folder, browsable,
its audio playable. Any manuscript with an
audio export can be open: the page names it on every request (`params.
manuscript`, and `?m=` on the audio urls), and `-m` is only the one the
page opens on. The phone reaches the
port over Tailscale (`tailscale serve --bg <port>`); the server itself
never leaves 127.0.0.1.

`/try-text` plays pasted Markdown through the Mac preview voice.
`/api/try-text` returns the MP3 directly and keeps it outside the manuscript.
"""

from __future__ import annotations

import json
import re
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from . import audiobook, branding, files_page

_RANGE = re.compile(r"bytes=(\d*)-(\d*)")
_PASTE_BODY_LIMIT = 64 * 1024


def make_handler(workspace: str | None, manuscript: str | None):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _json(self, status: int, body: dict[str, Any]) -> None:
            payload = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(payload)

        def _file(self, path: Path, head: bool = False,
                  save_as: str | None = None,
                  kind: str = "audio/mpeg") -> None:
            """The whole file, or the byte range the client asked for."""
            size = path.stat().st_size
            start, end = 0, size - 1
            m = _RANGE.match(self.headers.get("Range", "") or "")
            partial = False
            if m and (m.group(1) or m.group(2)):
                if m.group(1):
                    start = int(m.group(1))
                    end = int(m.group(2)) if m.group(2) else size - 1
                else:                       # bytes=-N → the last N bytes
                    start = max(size - int(m.group(2)), 0)
                end = min(end, size - 1)
                if start > end or start >= size:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                partial = True
            length = end - start + 1
            self.send_response(206 if partial else 200)
            self.send_header("Content-Type", kind)
            if kind.startswith("text/html"):
                # A manuscript's own HTML file opens apart from this app:
                # its scripts run, but cannot call the app's API.
                self.send_header("Content-Security-Policy", "sandbox allow-scripts")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(length))
            self.send_header("Cache-Control", "no-cache")
            if save_as:
                # A header is Latin-1; a manuscript's name may not be.
                plain = re.sub(r"[^A-Za-z0-9._-]+", "-", save_as)
                self.send_header("Content-Disposition", f'attachment; filename="{plain}"')
            if partial:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.end_headers()
            if head:
                return
            with path.open("rb") as fh:
                fh.seek(start)
                left = length
                while left > 0:
                    chunk = fh.read(min(65536, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)

        def _files(self, path: str, query: str, head: bool) -> None:
            """The Files page and the files it points at (files_page.py)."""
            prefix, _, rest = path.removeprefix("/").partition("/")
            name, rel = files_page.split_url(rest)
            try:
                s = audiobook.session(workspace, name or manuscript)
            except LookupError:
                self.send_error(404)
                return
            root = Path(s.manuscript["path"])
            name = s.manuscript["name"]
            if prefix == "raw":
                target = files_page.raw_file(root, rel)
                if target is None:
                    self.send_error(404)
                    return
                self._file(target, head=head, kind=files_page.content_type(target),
                           save_as=target.name if "download" in parse_qs(query) else None)
                return
            body = files_page.page(name, root, rel)
            if body is None:
                self.send_error(404)
                return
            payload = body.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if not head:
                self.wfile.write(payload)

        def _get(self, head: bool) -> None:
            path, _, query = self.path.partition("?")
            if path in {"/files", "/raw"} or path.startswith(("/files/", "/raw/")):
                self._files(path, query, head)
                return
            if path in {"/", "/index.html", "/try-text"}:
                payload = audiobook.app_html().encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                if not head:
                    self.wfile.write(payload)
                return
            if path == "/api/voices":
                named = (parse_qs(query).get("m") or [None])[0]
                try:
                    s = audiobook.session(workspace, named or manuscript)
                    self._json(200, audiobook.listen_voices(s.manuscript))
                except Exception as err:  # noqa: BLE001
                    self._json(500, {"error": str(err)})
                return
            if path == "/health":
                self._json(200, {"ok": True})
                return
            if branding.send(self, path, head=head):
                return
            if path.startswith(("/preview/", "/take/", "/stitched/",
                                "/voice-sample/")):
                named = (parse_qs(query).get("m") or [None])[0]
                try:
                    s = audiobook.session(workspace, named or manuscript)
                    target = audiobook.audio_file_for(s, path)
                except LookupError:
                    self.send_error(404)
                    return
                except Exception as err:  # noqa: BLE001
                    self._json(500, {"ok": False, "error": str(err)})
                    return
                if target is None or not target.exists():
                    self.send_error(404)
                    return
                keep = path.startswith("/stitched/") and "download" in parse_qs(query)
                self._file(target, head=head, save_as=(
                    f"{s.manuscript['name']}-{Path(path).name}" if keep else None))
                return
            self.send_error(404)

        def do_GET(self) -> None:
            self._get(head=False)

        def do_HEAD(self) -> None:
            self._get(head=True)

        def _try_text(self) -> None:
            # This request can start local synthesis. Accept only same-origin
            # browser requests and bound the body before reading it.
            self.close_connection = True
            host = self.headers.get("Host", "")
            name = host.partition(":")[0]
            if name not in {"localhost", "127.0.0.1"} and not name.endswith(".ts.net"):
                self._json(421, {"error": "Unknown host."})
                return
            try:
                origin = self.headers.get("Origin")
                if self.headers.get("X-AuthorLM") != "1" or (
                    origin and urlsplit(origin).netloc != host
                ):
                    self._json(403, {"error": "Open Try text from the audiobook page."})
                    return
                if self.headers.get_content_type() != "application/json":
                    self._json(415, {"error": "Expected a JSON request."})
                    return
                length = int(self.headers.get("Content-Length", "0"))
                if length > _PASTE_BODY_LIMIT:
                    self._json(413, {"error": "This paste is too long. Try a shorter passage."})
                    return
                if length <= 0:
                    raise ValueError("Paste some text to listen to.")
                body = json.loads(self.rfile.read(length))
                if not isinstance(body, dict) or not isinstance(body.get("markdown"), str):
                    raise ValueError("Paste some text to listen to.")
                named = body.get("manuscript")
                if named is not None and not isinstance(named, str):
                    raise ValueError("manuscript is a name")
                # The page's open manuscript, so its preview voice and
                # offered voices apply (2026-11-21: the server's default
                # manuscript read SMSTTD's Listen in another voice).
                s = audiobook.session(workspace, named or manuscript)
                voice = body.get("voice")
                if voice is not None and not isinstance(voice, str):
                    raise ValueError("voice is a name")
                payload = audiobook.render_pasted_preview(s.manuscript, body["markdown"],
                                                          voice or None)
            except (ValueError, RuntimeError, LookupError) as err:
                self._json(400, {"error": str(err)})
                return
            except Exception as err:  # noqa: BLE001 — the local server stays up
                self._json(500, {"error": f"Could not prepare audio ({type(err).__name__})."})
                return
            self.send_response(200)
            self.send_header("Content-Type", "audio/mpeg")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(payload)

        def do_POST(self) -> None:
            if self.path == "/api/try-text":
                self._try_text()
                return
            # The pronunciation workbench lives on this page too (author's
            # ruling 2026-09-26: "all in one place"); its transport is
            # unchanged, so the standalone `authorlm workbench` still works.
            if self.path not in ("/api/audiobook", "/api/workbench", "/api/devedit",
                                 "/api/forms", "/api/runs", "/api/style",
                                 "/api/workflow", "/api/boards", "/api/comic"):
                self.send_error(404)
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length) or b"{}")
                params = body.get("params") or {}
                if not params.get("manuscript"):
                    params["manuscript"] = manuscript
                if self.path == "/api/workbench":
                    from . import workbench
                    result = workbench.dispatch(body.get("method", ""), params,
                                                workspace=workspace)
                elif self.path == "/api/devedit":
                    # The developmental edit's review is a mode of this page
                    # too: the letter, its decisions, and one item at a time.
                    from . import devedit
                    result = devedit.dispatch(body.get("method", ""), params,
                                              workspace=workspace)
                elif self.path == "/api/forms":
                    # Merge forms: every open outside revision, ruled on
                    # and merged one file at a time (forms_page.py).
                    from . import forms_page
                    result = forms_page.dispatch(body.get("method", ""), params,
                                                 workspace=workspace)
                elif self.path == "/api/runs":
                    # Filters and lenses: browse, edit, and ask for runs
                    # (runs_page.py). No model call, no Google call.
                    from . import runs_page
                    result = runs_page.dispatch(body.get("method", ""), params,
                                                workspace=workspace)
                elif self.path == "/api/style":
                    # Style laws: browse, edit, add, retire by level
                    # (style_page.py); every write is the CLI verb's own.
                    from . import style_page
                    result = style_page.dispatch(body.get("method", ""), params,
                                                 workspace=workspace)
                elif self.path == "/api/workflow":
                    # Workflows: the per-essay editing workflow, one
                    # instance at a time (workflow_page.py); model turns go
                    # through the engine contract, as background jobs
                    # (workflow/jobs.py), so this request returns at once.
                    from . import workflow_page
                    result = workflow_page.dispatch(body.get("method", ""), params,
                                                    workspace=workspace,
                                                    background=True,
                                                    ahead=True)
                elif self.path == "/api/comic":
                    # The strip editor (comic_page.py): a comic series'
                    # strips, their art, balloons, comments and export.
                    from . import comic_page
                    result = comic_page.dispatch(body.get("method", ""), params,
                                                 workspace=workspace)
                elif self.path == "/api/boards":
                    # Boards: an essay beside its past versions, coloured
                    # by shared topic (boards.py); a topic match runs on
                    # its own thread, so this request returns at once.
                    from . import boards
                    result = boards.dispatch(body.get("method", ""), params,
                                             workspace=workspace)
                else:
                    result = audiobook.dispatch(body.get("method", ""), params,
                                                workspace=workspace)
                self._json(200, {"ok": True, "result": result})
            except (LookupError, ValueError, RuntimeError, KeyError) as err:
                self._json(400, {"ok": False, "error": str(err)})
            except Exception as err:  # noqa: BLE001 — a local shell reports, never dies
                self._json(500, {"ok": False, "error": f"{type(err).__name__}: {err}"})

        def log_message(self, format: str, *args) -> None:
            return

    return Handler


def rebuild_page(log=print) -> dict:
    """Rebuild the compiled page when a merge left it older than its
    sources (web_pages.py says why here, at start, before the port opens).
    Whatever happens, the server goes on to serve what is built."""
    from . import web_pages
    try:
        return web_pages.rebuild_if_stale("audiobook", log=log)
    except Exception as err:  # noqa: BLE001 — a failed build never stops the server
        log(f"  audiobook page not rebuilt: {type(err).__name__}: {err}")
        return {"page": "audiobook", "state": "failed", "detail": str(err)}


def run(workspace: str | None, manuscript: str | None, host: str = "127.0.0.1",
        port: int = 8792, open_browser: bool = True) -> None:
    rebuild_page()
    server = ThreadingHTTPServer((host, port), make_handler(workspace, manuscript))
    url = f"http://{host}:{server.server_port}/"
    # Open the session (and its worker) now, so the first request is
    # not the one that pays for the database open. Previews render when
    # first played, so nothing is rendered ahead.
    s = audiobook.session(workspace, manuscript)
    # The Merge forms page's listing is read in the background from now
    # on (about once a minute), so it is ready when the author arrives.
    try:
        from . import forms_page
        forms_page.warm(workspace, s.manuscript["name"])
        for name in forms_page.warm_all(workspace):
            if name != s.manuscript["name"]:
                print(f"  merge forms: reading {name} in the background")
    except Exception as err:  # noqa: BLE001 — the page reads on demand then
        print(f"  merge forms: background reading not started ({err})")
    print(f"audiobook page for {s.manuscript['name']}: {url}")
    print("  phone: tailscale serve --bg "
          f"{server.server_port}   (then https://<mac>.<tailnet>.ts.net)")
    if open_browser:
        threading.Timer(0.3, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
