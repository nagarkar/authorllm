"""`scripts/sandbox_server.sh`: the throwaway page works on a copy, carries no
credential, and leaves the real workspace as it was.

Hermetic: the "real" home here is a temporary one with one small manuscript.
The page itself must be built (tests/run_all.py builds it).
"""

from __future__ import annotations

import os
import re
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT.parent / "scripts" / "sandbox_server.sh"

def check(label: str, cond: bool, detail: object = "") -> None:
    status = "ok" if cond else "FAIL"
    print(f"  [{status}] {label}"
          + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        raise AssertionError(label)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _home() -> tuple[Path, Path]:
    """A home with a workspace, a manuscript in it, and a Google token."""
    home = Path(tempfile.mkdtemp()).resolve()
    book = home / "books" / "MS"
    book.mkdir(parents=True)
    (book / "one.md").write_text("# One\n\nA paragraph.\n", encoding="utf-8")
    outside = Path(tempfile.mkdtemp()).resolve()
    (outside / "two.md").write_text("# Two\n", encoding="utf-8")
    (book / "linked.md").symlink_to(outside / "two.md")
    for name, path in (("MS", book), ("Elsewhere", outside)):
        subprocess.run([sys.executable, "-m", "authorlm.cli", "-w", str(home),
                        "init", "--name", name, "--path", str(path),
                        "--extraction", "off"],
                       cwd=ROOT, check=True, capture_output=True)
    (home / ".authorlm" / "gdocs_token.json").write_text("{}", encoding="utf-8")
    return home, book


def _env(home: Path) -> dict:
    # The script takes python3 from PATH: make it the one running the suite.
    path = f"{Path(sys.executable).parent}:{os.environ['PATH']}"
    return {**os.environ, "PATH": path, "HOME": str(home), "AUTHORLM_WORKSPACE": str(home),
            "AUTHORLM_ENV": str(home / "none.env"), "GEMINI_API_KEY": "real-key",
            "AUTHORLM_GDOCS_TOKEN": "real-token", "AUTHORLM_SKIP_WEB_BUILD": "1"}


def test_declines_the_real_port() -> None:
    r = subprocess.run([str(SCRIPT), "8792"], capture_output=True, text=True)
    check("the real server's port is declined",
          r.returncode == 1 and "declined" in r.stderr, r.stderr)


def test_works_on_a_copy() -> None:
    home, book = _home()
    port = _free_port()
    log = home / "sandbox.log"
    with open(log, "w", encoding="utf-8") as out:
        proc = subprocess.Popen([str(SCRIPT), str(port), "MS"], env=_env(home),
                                stdout=out, stderr=subprocess.STDOUT)
    try:
        up = False
        for _ in range(120):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2) as r:
                    up = r.status == 200
                break
            except OSError:
                if proc.poll() is not None:
                    break
                time.sleep(0.5)
        text = log.read_text(encoding="utf-8")
        check("the page answers", up, text)
        copy = Path(re.search(r"^sandbox copy: (.+)$", text, re.M).group(1))
        with sqlite3.connect(copy / ".authorlm" / "authorlm.db") as db:
            paths = dict(db.execute("SELECT name, path FROM manuscripts"))
        check("every manuscript path is in the copy",
              all(Path(p).is_relative_to(copy) for p in paths.values()), paths)
        check("the manuscript was copied",
              (Path(paths["MS"]) / "one.md").read_text(encoding="utf-8")
              == (book / "one.md").read_text(encoding="utf-8"))
        check("a link is copied as a file, not a way back to the real one",
              not (Path(paths["MS"]) / "linked.md").is_symlink())
        check("a manuscript outside the home folder is left empty",
              not list(Path(paths["Elsewhere"]).iterdir()))
        check("no Google token in the copy",
              not (copy / ".authorlm" / "gdocs_token.json").exists())
        check("no Google client secret in its config",
              not re.search(r"^\s*client_secret\s*=",
                            (copy / "config.toml").read_text(encoding="utf-8"), re.M))
        pid = subprocess.run(["lsof", "-tnP", f"-iTCP:{port}", "-sTCP:LISTEN"],
                             capture_output=True, text=True).stdout.split()[0]
        env = subprocess.run(["ps", "eww", "-p", pid], capture_output=True,
                             text=True).stdout
        check("no key or token reaches the server",
              "real-key" not in env and "real-token" not in env)
        check("its workspace is the copy", f"AUTHORLM_WORKSPACE={copy}" in env)
        with sqlite3.connect(home / ".authorlm" / "authorlm.db") as db:
            real = dict(db.execute("SELECT name, path FROM manuscripts"))
        check("the real database still names the real folder",
              Path(real["MS"]).resolve() == book, real)
    finally:
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=20)
    check("stopping it deletes the copy", not copy.exists())


if __name__ == "__main__":
    if sys.platform != "darwin":
        print("SKIP: the sandbox script is for the Mac")
        sys.exit(0)
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            print(name)
            fn()
    print("all sandbox server checks passed")
