"""A workspace that lives on another machine.

AuthorLM's database and manuscript folders are on one machine. A second
machine that has only the code reaches them through one key in its own
`.env` (gitignored, so no host name enters the repo):

    AUTHORLM_REMOTE=<user>@<host>

When the key is set, the `authorlm` and `authorlm-mcp` commands hand
themselves to the same command on that machine over `ssh` (a key login,
never a password prompt) and nothing runs here. Unset, the default, the
workspace is local and this module only calls the real entry points.

What follows from running there:

- Standard input, output and the exit status pass through, so heredocs and
  pipes work as they do locally, and the MCP server speaks over the same
  connection.
- A path in an argument (`--path`, `--out`, `--file`) names a file on that
  machine, not this one.
- A verb that opens a browser or serves a page does so on that machine.

Run here even when the key is set: `setup` and `doctor` (they are about
this machine), and any call that names its workspace with `-w`.

Only the two installed commands forward. `python -m authorlm.cli` and the
functions in `cli` and `api` always work on this machine, so a test run
never reaches another machine's workspace.

This module imports nothing outside the standard library before it
forwards, so a machine that only forwards needs the package and no
dependency: `pip install -e . --no-deps`.
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys

from . import paths

REMOTE_ENV = "AUTHORLM_REMOTE"
# Verbs about this machine: they run here whatever the key says.
LOCAL_VERBS = frozenset({"setup", "doctor"})
# Global flags that take a value, so the word after one is not the verb.
_VALUE_FLAGS = frozenset({"-w", "--workspace", "-m", "--manuscript"})

# Replaces this process with the forwarded one. A module attribute so a
# test can record the command without running it.
_exec = os.execvp


def target() -> str:
    """The `<user>@<host>` this checkout's `.env` names, or ''."""
    paths.load_env()
    return os.environ.get(REMOTE_ENV, "").strip()


def verb(argv: list[str]) -> str:
    """The first word of `argv` that is not a global flag or its value."""
    skip = False
    for word in argv:
        if skip:
            skip = False
        elif word in _VALUE_FLAGS:
            skip = True
        elif not word.startswith("-"):
            return word
    return ""


def names_workspace(argv: list[str]) -> bool:
    return any(word in ("-w", "--workspace") or word.startswith("--workspace=")
               for word in argv)


def runs_here(argv: list[str]) -> bool:
    """True when this call must not be forwarded."""
    return (not target() or names_workspace(argv)
            or verb(argv) in LOCAL_VERBS)


def ssh_command(host: str, program: str, argv: list[str], *,
                tty: bool = False) -> list[str]:
    """The `ssh` call that runs `program argv` on `host`.

    The command goes through that account's own login shell, started as it
    is for a terminal, because that is where its PATH is set. The key is
    emptied for the command there: a machine whose own `.env` named a third
    one (or this one) would otherwise forward again without end.
    """
    inner = f"{REMOTE_ENV}= exec {shlex.join([program, *argv])}"
    remote = f'exec "$SHELL" -lic {shlex.quote(inner)}'
    return ["ssh", "-o", "BatchMode=yes", *(["-t"] if tty else []),
            host, remote]


def _forward(program: str, argv: list[str], *, tty: bool) -> None:
    sys.stdout.flush()
    sys.stderr.flush()
    _exec("ssh", ssh_command(target(), program, argv, tty=tty))


def cli_main(argv: list[str] | None = None) -> None:
    """The `authorlm` command. An explicit `argv` (a caller in this
    process) is never forwarded."""
    if argv is None and not runs_here(sys.argv[1:]):
        _forward("authorlm", sys.argv[1:],
                 tty=sys.stdin.isatty() and sys.stdout.isatty())
        return
    from .cli import main

    main(argv)


def mcp_main() -> None:
    """The `authorlm-mcp` command."""
    if target():
        _forward("authorlm-mcp", [], tty=False)
        return
    from .mcp_server import main

    main()


def doctor_check() -> dict:
    """`authorlm doctor`: where the workspace is, and that it answers."""
    host = target()
    name = "Workspace machine"
    detail = f"{REMOTE_ENV} in {paths.env_path()}"
    if not host:
        return {"name": name, "ok": True, "state": "this machine",
                "detail": f"{detail} is not set", "fix": ""}
    if not shutil.which("ssh"):
        return {"name": name, "ok": False, "state": "ssh is not installed",
                "detail": detail, "fix": "install OpenSSH"}
    try:
        done = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", host,
             'exec "$SHELL" -lic "command -v authorlm authorlm-mcp"'],
            capture_output=True, text=True, timeout=30, check=False)
        ok, why = done.returncode == 0, done.stderr.strip().splitlines()[-1:]
    except subprocess.TimeoutExpired:
        ok, why = False, ["no answer in 30 seconds"]
    if ok:
        return {"name": name, "ok": True, "state": f"{host}, reachable",
                "detail": f"{detail}; authorlm and authorlm-mcp run there",
                "fix": ""}
    return {"name": name, "ok": False,
            "state": f"{host} did not answer or has no authorlm",
            "detail": f"{detail}" + (f"; {why[0]}" if why else ""),
            "fix": f"check 'ssh {host}' logs in with a key and that "
                   "authorlm is installed there; or remove the key to work "
                   "on this machine"}
