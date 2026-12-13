"""`AUTHORLM_REMOTE`: the installed commands forward to the workspace's
machine, and nothing else does (`authorlm/remote.py`).

Hermetic: `remote._exec` is replaced, so no `ssh` runs.
"""

from __future__ import annotations

import contextlib
import io
import os
import shlex
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from authorlm import remote


def check(label: str, cond: bool, detail: object = "") -> None:
    status = "ok" if cond else "FAIL"
    print(f"  [{status}] {label}"
          + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        raise AssertionError(label)


class _Setup:
    """A temp `.env` holding the key (or not), a recorded `_exec`, and the
    process arguments a real command would see."""

    def __init__(self, host: str | None, argv: list[str]):
        self.host, self.argv = host, argv
        self.calls: list[list[str]] = []

    def __enter__(self):
        self._td = tempfile.TemporaryDirectory()
        env = Path(self._td.name) / ".env"
        env.write_text(f"AUTHORLM_REMOTE={self.host}\n" if self.host else "",
                       encoding="utf-8")
        self._saved = {k: os.environ.get(k)
                       for k in ("AUTHORLM_ENV", "AUTHORLM_REMOTE")}
        os.environ["AUTHORLM_ENV"] = str(env)
        os.environ.pop("AUTHORLM_REMOTE", None)
        self._exec, self._argv = remote._exec, sys.argv
        remote._exec = lambda prog, cmd: self.calls.append(cmd)
        sys.argv = ["authorlm", *self.argv]
        return self

    def __exit__(self, *exc):
        remote._exec, sys.argv = self._exec, self._argv
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._td.cleanup()


def _remote_words(cmd: list[str]) -> list[str]:
    """The program and arguments the other machine ends up running."""
    shell = shlex.split(cmd[-1])            # … exec $SHELL -lic '<inner>'
    words = shlex.split(shell[-1])          # AUTHORLM_REMOTE= exec prog args >&3 3>&-
    assert words[-2:] == [">&3", "3>&-"], words
    return words[:-2]


def test_cli_forwards_with_arguments_intact():
    args = ["-m", "My Book", "style", "add", "tone", "it's \"plain\"; $HOME"]
    with _Setup("me@elsewhere", args) as s:
        remote.cli_main()
        check("one ssh call", len(s.calls) == 1, s.calls)
        cmd = s.calls[0]
        check("to the named machine", cmd[0] == "ssh" and cmd[-2] == "me@elsewhere", cmd)
        check("never asks for a password", "BatchMode=yes" in cmd, cmd)
        words = _remote_words(cmd)
        check("the key is emptied there", words[0] == "AUTHORLM_REMOTE=", words)
        check("the shell's startup output is kept off the command's",
              cmd[-1].startswith('exec 3>&1 1>&2; exec "$SHELL" -lic '), cmd[-1])
        check("every argument arrives as typed",
              words[1:] == ["exec", "authorlm", *args], words)


def test_mcp_forwards():
    with _Setup("me@elsewhere", []) as s:
        remote.mcp_main()
        check("one ssh call", len(s.calls) == 1, s.calls)
        check("no terminal is asked for", "-t" not in s.calls[0], s.calls[0])
        check("runs the server there",
              _remote_words(s.calls[0])[1:] == ["exec", "authorlm-mcp"])


def test_what_runs_here():
    with _Setup("me@elsewhere", []):
        check("doctor is about this machine", remote.runs_here(["doctor"]))
        check("setup is about this machine",
              remote.runs_here(["setup", "--workspace", "/tmp/x"]))
        check("a named workspace is local",
              remote.runs_here(["-w", "/tmp/x", "status"]))
        check("a named workspace after the verb is local",
              remote.runs_here(["status", "--workspace=/tmp/x"]))
        for spelled in (["-w/tmp/x", "status"], ["--work", "/tmp/x", "status"],
                        ["status", "--works=/tmp/x"]):
            check(f"a named workspace is local: {spelled}",
                  remote.runs_here(spelled))
        check("--words is another flag, not the workspace",
              not remote.runs_here(["workflow", "decide", "1", "--words", "x"]))
        check("a manuscript called doctor, the flag cut short, is not the verb",
              not remote.runs_here(["--manu", "doctor", "status"])
              and not remote.runs_here(["-mdoctor", "status"]))
        check("a manuscript called doctor is not the verb",
              not remote.runs_here(["-m", "doctor", "status"]))
        check("an ordinary verb goes there", not remote.runs_here(["status"]))
    with _Setup(None, []):
        check("no key: everything is local", remote.runs_here(["status"]))


def test_a_caller_in_this_process_is_never_forwarded():
    with _Setup("me@elsewhere", ["status"]) as s:
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                remote.cli_main(["--help"])
        except SystemExit:
            pass
        check("an explicit argv runs here", s.calls == [], s.calls)


def test_python_dash_m_is_never_forwarded():
    """The road every test and script uses: `python -m authorlm.cli`."""
    with _Setup("nobody@host.invalid", []):
        with tempfile.TemporaryDirectory() as td:
            done = subprocess.run(
                [sys.executable, "-m", "authorlm.cli", "_manuscripts"],
                cwd=ROOT, capture_output=True, text=True, timeout=120,
                env={**os.environ, "HOME": td})
        text = done.stdout + done.stderr
        check("no ssh was tried", "ssh" not in text and "host.invalid" not in text,
              text[-400:])


def test_doctor_on_a_forwarding_only_install():
    """No dependency installed: `doctor` still reports the machine."""
    import builtins

    real = builtins.__import__

    def no_cli(name, globals=None, locals=None, fromlist=(), level=0):
        if level == 1 and fromlist == ("main",) and name == "cli":
            raise ModuleNotFoundError("No module named 'llmlm'", name="llmlm")
        return real(name, globals, locals, fromlist, level)

    with _Setup("me@elsewhere", ["doctor"]) as s:
        saved, remote.doctor_check = remote.doctor_check, lambda: {
            "name": "Workspace machine", "ok": True, "state": "me@elsewhere",
            "detail": "d", "fix": ""}
        builtins.__import__ = no_cli
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out):
                remote.cli_main()
        finally:
            builtins.__import__ = real
            remote.doctor_check = saved
        check("nothing is forwarded", s.calls == [], s.calls)
        check("the machine is reported, and what was not checked",
              "[ok] Workspace machine: me@elsewhere" in out.getvalue()
              and "forwarding install only" in out.getvalue(), out.getvalue())


def test_entry_points_are_the_forwarders():
    scripts = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["scripts"]
    check("authorlm", scripts["authorlm"] == "authorlm.remote:cli_main", scripts)
    check("authorlm-mcp", scripts["authorlm-mcp"] == "authorlm.remote:mcp_main", scripts)


def test_doctor_reports_the_machine():
    with _Setup(None, []):
        c = remote.doctor_check()
        check("no key: this machine", c["ok"] and c["state"] == "this machine", c)


def main() -> None:
    tests = [
        test_cli_forwards_with_arguments_intact,
        test_mcp_forwards,
        test_what_runs_here,
        test_a_caller_in_this_process_is_never_forwarded,
        test_python_dash_m_is_never_forwarded,
        test_doctor_on_a_forwarding_only_install,
        test_entry_points_are_the_forwarders,
        test_doctor_reports_the_machine,
    ]
    for t in tests:
        print(f"{t.__name__}:")
        t()
    print("ALL CHECKS PASSED")


if __name__ == "__main__":
    main()
