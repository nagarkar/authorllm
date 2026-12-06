"""Exit and Archive on a workflow instance (core.archive).

Source: the author's question about the Workflows page: "What does the close
button at the top right do? ... We need to have 'exit' and 'archive' buttons
to clarify what is being done. If archive is not implemented, do so."

These checks pin: archiving records an `archive` decision with the step it
ended at, ends an open instance (step done, never counted as finished), and
leaves the essay file untouched; archiving twice is refused; the overview
and the instance view mark it; `workflow list` hides it unless --archived;
`workflow archive` asks to confirm and takes --yes; the page has Exit and
Archive buttons, Archive confirms first, and archived instances hide behind
"Show archived".

Hermetic: a temp workspace, fake engines; no network.
Run: python3 tests/test_workflow_archive.py
"""
from __future__ import annotations

import contextlib
import io
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_workflow_page as tp  # noqa: E402,F401  (scrubs the env, registers the fake)
from test_workflow_page import call, raises, world  # noqa: E402

from authorlm.cli import main as cli_main  # noqa: E402

PASSED = 0
WEB = Path(__file__).resolve().parents[1] / "web" / "audiobook" / "src"


def check(label: str, cond: bool, detail: object = "") -> None:
    global PASSED
    print(f"  [{'ok' if cond else 'FAIL'}] {label}"
          + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        raise AssertionError(label)
    PASSED += 1


def _cli(ws: str, *argv, stdin: str | None = None) -> str:
    out = io.StringIO()
    old = sys.stdin
    if stdin is not None:
        sys.stdin = io.StringIO(stdin)
    try:
        with contextlib.redirect_stdout(out):
            cli_main(["--workspace", ws, "-m", "MS", "workflow", *argv])
    finally:
        sys.stdin = old
    return out.getvalue()


def test_archive_page() -> None:
    with world() as (ws, root):
        before = (root / "one.md").read_text()
        iid = call(ws, "start", essay="one", kind="refine", brief="tighten it")["id"]
        call(ws, "advance", id=iid)
        out = call(ws, "archive", id=iid, reason="done elsewhere")
        check("archive answers with the instance", out == {"id": iid, "archived": True}, out)
        v = call(ws, "instance", id=iid)
        check("the instance ends at done, not finished",
              v["instance"]["step"] == "done" and not v["instance"]["finished_at"], v["instance"])
        check("the view carries the archive with its step and reason",
              v["archived"] and v["archived"]["step"] == "letter"
              and v["archived"]["reason"] == "done elsewhere", v["archived"])
        check("the decision record holds it",
              any(d["kind"] == "archive" for d in v["decisions"]), v["decisions"])
        check("the essay file is untouched", (root / "one.md").read_text() == before)
        ov = call(ws, "overview")
        row = next(i for e in ov["essays"] for i in e["instances"] if i["id"] == iid)
        check("the overview marks it archived", row["archived"] is True, row)
        raises(lambda: call(ws, "archive", id=iid), "already archived")
        # A new instance of the same essay can start once the old one is archived.
        new = call(ws, "start", essay="one", kind="refine", brief="again")["id"]
        check("a new instance starts after an archive", new != iid)


def test_archive_cli() -> None:
    with world() as (ws, _root):
        iid = call(ws, "start", essay="one", kind="refine", brief="b")["id"]
        try:
            _cli(ws, "archive", iid, stdin="")
            refused = False
        except SystemExit:
            refused = True
        except ValueError:
            refused = True
        v = call(ws, "instance", id=iid)
        check("without --yes and no terminal nothing is archived", not v["archived"], (refused, v["archived"]))
        out = json.loads(_cli(ws, "archive", iid, "--yes", "--reason", "gone", "--json"))
        check("--yes archives", out["id"] == iid and out["archived"]["kind"] == "archive", out)
        rows = json.loads(_cli(ws, "list", "--json"))
        check("list hides archived instances", all(r["id"] != iid for r in rows), rows)
        rows = json.loads(_cli(ws, "list", "--archived", "--json"))
        check("list --archived shows them", any(r["id"] == iid and r["archived"] for r in rows), rows)


def test_page_buttons() -> None:
    wf = (WEB / "Workflows.tsx").read_text()
    check("the nav fold no longer says Close", '"Change" : "Close"' not in wf)
    check("Exit leaves the view and calls nothing",
          'onClick={() => onRoute({ essay: "", instance: "", step: "" })}' in wf and ">Exit</button>" in wf)
    check("Archive asks to confirm before it runs",
          wf.index("window.confirm(`Archive") < wf.index('run("archive"'))
    check("the confirmation says the essay and its Doc tab are not touched",
          "The essay file and its Doc tab are not touched." in wf)
    check("archived instances hide behind Show archived",
          "Show archived" in wf and "!i.archived || i.id === route.instance" in wf)


def main() -> None:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        print(t.__name__)
        t()
    print(f"{PASSED} checks passed")


if __name__ == "__main__":
    main()
