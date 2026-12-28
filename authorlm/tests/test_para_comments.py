"""Comments on a paragraph of the audiobook page, answered by an agent
(authorlm/para_comments.py, reference.py), hermetic.

Owner, 2026-12-15: "In any paragraph, I'd like to add a comment or a
question and have the agent respond to it ... The response can be a form
added ... or it may just be an inline edit that shows up directly. If I
ask for an inline edit, that should done. Default is a form." and "if the
commetn or equestion requires a chagne in the course, you can direct me to
a cluade chat session". These checks pin:

- the table, and the page's methods on `audiobook.dispatch`;
- the manuscript's reference.toml: what a turn carries whole, what it
  reads on request, and that nothing is cut short;
- each of the four outcomes on a fake engine (registered the way
  test_workflow_page.py does): answer, form (staged on the Doc fake), an
  inline edit, and a prompt for a chat session;
- with no Google Doc, the proposed wording stays in the thread, says why,
  and can be applied as an inline edit;
- a thread finds its paragraph again after an edit (by id, by text, by
  place), and is shown on its earlier wording when it cannot;
- a turn the server stopped under is shown as interrupted, with a retry;
- a billed engine is never started by a comment alone;
- the engines carry this turn kind's own protocol and reply schema.

No model is called; Google is test_passes.py's `_SurgicalDocFake`.
Run: python3 tests/test_para_comments.py
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

# test_audio pins the config, .env and client away from the real ones on
# import, and owns the audiobook fixture.
import test_audio as ta  # noqa: E402
from test_audio import _book_copy, _workspace, check  # noqa: E402
from test_passes import _SurgicalDocFake  # noqa: E402

from authorlm import (api, audio, audiobook, gdocs, para_comments as pc,  # noqa: E402
                      reference)
from authorlm import forms_page as audiobook_forms  # noqa: E402
from authorlm import generation as gen  # noqa: E402
from authorlm import engines  # noqa: E402,F401  (fills the registry first)
from authorlm.engines import base, catalogue as cat  # noqa: E402
from authorlm.engines.claude_headless import ClaudeHeadlessEngine  # noqa: E402
from authorlm.normalize import normalize_markdown  # noqa: E402
from authorlm.revisions import strip_embed_lines  # noqa: E402
from authorlm.workflow import contract  # noqa: E402

STEM = "kindness"
FILE = "kindness.md"


class FakeEngine:
    """Answers the next scripted reply; remembers what it was sent."""

    name, model = "claude-headless", "fake-model"

    def __init__(self) -> None:
        self.queue: list[dict] = []
        self.sent: list[tuple[dict, str]] = []
        self.session_ref: str | None = None
        self.gate: threading.Event | None = None
        self.fail: str | None = None

    def send(self, context: dict, message: str) -> dict:
        base.report_progress(requests=1, last="reference_text")
        if self.gate is not None:
            self.gate.wait(10)
        if self.fail:
            raise base.EngineError(self.fail)
        self.sent.append((context, message))
        self.session_ref = f"fake-ref-{len(self.sent)}"
        reply = {"outcome": "answer", "text": "An answer.", "proposed": None,
                 "reason": "", "chat_request": "", **self.queue.pop(0)}
        return {**reply, "usage": {"input": 10, "cached": 0, "output": 5,
                                   "dollars": 0.0, "est_subscription": 0.01},
                "requests": [], "engine": self.name, "model": self.model}


FAKE = FakeEngine()
contract.register_engine("claude-headless", lambda model: FAKE)
contract.register_engine("openai-api", lambda model: FAKE)


def call(method: str, **params) -> dict:
    return audiobook.dispatch(method, {"manuscript": "Scratch", **params},
                              workspace=WS, inline=True)


def sections(s) -> list[dict]:
    chapter = gen.load_chapter(s.root, gen.load_book(s.root), STEM)
    return gen.speech_of(chapter)


def paragraph(s, n: int = 0) -> dict:
    """The n-th plain paragraph of the chapter that is one block of its file."""
    found = []
    for x in sections(s):
        block = s._locate(STEM, x["id"])[2]
        if x.get("kind", "paragraph") == "paragraph" and block is not None \
                and "[" not in block["markdown"] and "\n" not in block["markdown"]:
            found.append(x)
    return found[n]


def thread_of(view: dict, thread: str) -> dict:
    return next(t for t in view["threads"] if t["id"] == thread)


def text_of(s) -> str:
    return (Path(s.manuscript["path"]) / FILE).read_text(encoding="utf-8")


@contextlib.contextmanager
def _home():
    """A scratch home folder, so `~` in a reference path is tested without
    touching the real one."""
    import os
    saved = os.environ.get("HOME")
    home = Path(tempfile.mkdtemp(prefix="authorlm-home-")).resolve()
    os.environ["HOME"] = str(home)
    try:
        yield home
    finally:
        if saved is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = saved
        shutil.rmtree(home, ignore_errors=True)


@contextlib.contextmanager
def _google(fake):
    saved = (gdocs.get_service, gdocs.get_docs_service)
    gdocs.get_service = lambda *a, **k: fake
    gdocs.get_docs_service = lambda *a, **k: fake
    try:
        yield
    finally:
        gdocs.get_service, gdocs.get_docs_service = saved


@contextlib.contextmanager
def _no_google():
    def boom(*_a, **_k):
        raise AssertionError("a Google service was asked for")
    saved = (gdocs.get_service, gdocs.get_docs_service)
    gdocs.get_service = gdocs.get_docs_service = boom
    try:
        yield
    finally:
        gdocs.get_service, gdocs.get_docs_service = saved


# ------------------------------------------------------------ reference

def check_reference(s) -> None:
    root = Path(s.manuscript["path"])
    check("no reference.toml: no reference material, not generated",
          reference.load(s.manuscript).files == []
          and reference.load(s.manuscript).generated is None)
    with _home() as home:
        course = home / "course"
        course.mkdir()
        (course / "01 Kindness.md").write_text("LESSON ONE: kindness is shown. " * 20)
        (course / "02 Clichés and echoes.md").write_text("LESSON TWO. " * 30)
        (course / "38 Rule set - Showing.md").write_text("RULES: show. " * 10)
        (course / "notes.txt").write_text("not reference")
        tilde = "~/course"
        (root / reference.FILENAME).write_text(
            f'files = ["{tilde}/[0-4][0-9] *.md", "{home}/elsewhere.md", '
            f'"{tilde}/missing.md"]\nwhole = ["{tilde}/3[89] *.md"]\n\n'
            '[generated]\nfrom = "the lessons of the course"\n'
            'by = "scripts/make-chapters.py"\n', encoding="utf-8")
        ref = reference.load(s.manuscript)
        check("a glob under ~ names the reference files, in order",
              [f.name for f in ref.files] == ["01 Kindness.md",
                                              "02 Clichés and echoes.md",
                                              "38 Rule set - Showing.md"],
              [f.name for f in ref.files])
        check("a home path written in full and a missing file are left out and named",
              len(ref.problems) == 2 and "write the home folder as ~" in ref.problems[0]
              and "no such file" in ref.problems[1], ref.problems)
        check("the manuscript is marked generated, with its source and script",
              ref.generated == {"from": "the lessons of the course",
                                "by": "scripts/make-chapters.py"}, ref.generated)
        check("a lesson's name spells its chapter file's",
              reference.slug("02 Clichés and echoes.md") == "02-cliches-and-echoes"
              and reference.source_of(ref, "01-kindness.md").name == "01 Kindness.md")
        fits = reference.plan(ref, "01-kindness.md", limit=10_000)
        check("a set that fits one turn is sent whole",
              fits["all"] and len(fits["whole"]) == 3 and not fits["on_request"])
        tight = reference.plan(ref, "01-kindness.md", limit=800)
        check("a set that does not fit: the chapter's source and the `whole` "
              "files whole, the rest by name; no file is cut short",
              not tight["all"]
              and [f.name for f in tight["whole"]] == ["01 Kindness.md",
                                                       "38 Rule set - Showing.md"]
              and [f.name for f in tight["on_request"]] == ["02 Clichés and echoes.md"]
              and all(len(f.text()) == f.chars for f in tight["whole"]), tight)
        blocks = pc.standing_blocks(s.db, s.manuscript, FILE, ref, tight)
        joined = "\n\n".join(blocks)
        check("the standing blocks say what is whole and what is read on request",
              "2 are given whole and 1 are listed by name" in joined
              and "REFERENCE, whole: 01 Kindness.md (the source of this chapter)" in joined
              and "- 02 Clichés and echoes.md" in joined
              and "LESSON TWO" not in joined, joined[:600])
        check("the standing blocks say the manuscript is generated",
              "generated from the lessons of the course by scripts/make-chapters.py"
              in joined)
        reader = cat.BookReader(WS, "Scratch")
        text, entry = cat.run(reader, "reference_list", {})
        check("reference_list names the files", "02 Clichés and echoes.md" in text
              and entry["declined"] is None, text)
        text, entry = cat.run(reader, "reference_text",
                              {"name": "02 Clichés and echoes.md"})
        check("reference_text serves a named file whole",
              text == "LESSON TWO. " * 30 and entry["declined"] is None)
        text, entry = cat.run(reader, "reference_text", {"name": "notes.txt"})
        check("a file outside the reference material is declined",
              entry["declined"] and "not in this manuscript's reference" in text, text)
        text, entry = cat.run(reader, "reference_text", {"name": "../toc.toml"})
        check("a path is declined", bool(entry["declined"]), text)
        (root / reference.FILENAME).unlink()


# ------------------------------------------------------------ outcomes

def check_answer(s) -> None:
    check("the table is there, empty",
          s.db.one("SELECT COUNT(*) AS n FROM paragraph_comments")["n"] == 0)
    check("the methods are on the page's list",
          all(m in audiobook.METHODS for m in pc.METHODS))
    check("a chapter with no comments has no threads",
          call("comments", stem=STEM)["threads"] == [])
    try:
        call("comment", stem=STEM, id=paragraph(s)["id"], text="   ")
        check("an empty comment is not taken", False)
    except ValueError as err:
        check("an empty comment is not taken", "write a comment" in str(err))
    try:
        call("comment", stem=STEM, id="0" * 32, text="Why?")
        check("a paragraph that is not there is said so", False)
    except LookupError as err:
        check("a paragraph that is not there is said so", "has changed" in str(err))
    para = paragraph(s)
    before = text_of(s)
    FAKE.queue.append({"outcome": "answer",
                       "text": "Because the lesson ref" "uses to name the feeling."})
    with _no_google():
        out = call("comment", stem=STEM, id=para["id"], text="Why this verb?")
    view = call("comments", stem=STEM)
    t = thread_of(view, out["thread"])
    item = t["items"][0]
    check("a question gets words only, under its paragraph",
          t["sectionId"] == para["id"] and t["found"] == "id"
          and item["state"] == "done" and item["outcome"] == "answer"
          and item["comment"] == "Why this verb?" and not item["proposed"]
          and not item["formStaged"] and item["applied"] is None, item)
    check("the banned verb is reworded before the owner sees it",
          item["answer"] == "Because the lesson declines to name the feeling.",
          item["answer"])
    check("an answer changes nothing in the file", text_of(s) == before)
    context, message = FAKE.sent[-1]
    check("the turn carries this turn kind's protocol and reply schema",
          "senior" in context["protocol"] and "{catalogue}" in context["protocol"]
          and context["reply_schema"] is pc.REPLY_SCHEMA
          and context["manuscript"] == "Scratch" and context["essay"] == FILE)
    check("the message holds the chapter, the paragraph and the comment",
          f"THE CHAPTER, {FILE}" in message and before.strip()[:60] in message
          and para["text"] in message and "HIS COMMENT:\n\nWhy this verb?" in message,
          message[-500:])
    check("the prompt never uses the banned words",
          "ref" "us" not in pc.PROMPT_FILE.read_text().lower())
    check("the engine and what it cost are kept on the row",
          item["engine"] == "claude-headless" and item["model"] == "fake-model")
    # A follow-up: the thread so far goes with it.
    FAKE.queue.append({"text": "Yes, keep it."})
    call("comment", stem=STEM, id=para["id"], text="So keep it?", thread=out["thread"])
    context, message = FAKE.sent[-1]
    check("a follow-up carries the thread so far and resumes its session",
          len(context["turns"]) == 1 and context["turns"][0]["message"] == "Why this verb?"
          and "[answer] Because the lesson declines" in context["turns"][0]["reply"]["text"]
          and context["session_ref"] == "fake-ref-1"
          and "HIS FOLLOW-UP:\n\nSo keep it?" in message, context["turns"])
    t = thread_of(call("comments", stem=STEM), out["thread"])
    check("the follow-up is on the same thread, in order",
          [i["comment"] for i in t["items"]] == ["Why this verb?", "So keep it?"])


def check_no_doc_then_apply(s) -> None:
    para = paragraph(s)
    found = s._locate(STEM, para["id"])[2]
    new = found["markdown"].rstrip(".") + ", plainly."
    before = text_of(s)
    FAKE.queue.append({"outcome": "form", "text": "It reads flat; I made it plain.",
                       "proposed": new, "reason": "plainer"})
    with _no_google():
        out = call("comment", stem=STEM, id=para["id"], text="This is flat.")
    item = thread_of(call("comments", stem=STEM), out["thread"])["items"][-1]
    check("no Google Doc: the change is not lost and nothing fails silently",
          item["state"] == "done" and item["outcome"] == "form"
          and not item["formStaged"] and item["proposed"] == new
          and "needs the manuscript's Google Doc" in item["formWhy"]
          and item["canApply"] and text_of(s) == before, item)
    done = call("commentApply", comment=item["id"])
    view = call("comments", stem=STEM)
    t = thread_of(view, out["thread"])
    item = t["items"][-1]
    check("Apply as an inline edit writes the proposed wording, once",
          done["changed"] and new in text_of(s) and found["markdown"] not in text_of(s)
          and item["applied"] == {"old": found["markdown"], "new": new}
          and not item["canApply"], item)
    now = {x["id"]: x for x in sections(s)}
    check("the thread follows its paragraph to the new id (found by place)",
          t["sectionId"] in now and t["sectionId"] != para["id"]
          and "plainly" in now[t["sectionId"]]["text"] and t["found"] == "place", t)
    check("and stays there on the next read (found by id)",
          thread_of(call("comments", stem=STEM), out["thread"])["found"] == "id")
    try:
        call("commentApply", comment=item["id"])
        check("an applied wording is not applied twice", False)
    except ValueError as err:
        check("an applied wording is not applied twice", "no wording waiting" in str(err))


def check_inline(s) -> None:
    root = Path(s.manuscript["path"])
    para = paragraph(s, 1)
    found = s._locate(STEM, para["id"])[2]
    new = found["markdown"] + " Truly."
    FAKE.queue.append({"outcome": "inline", "text": "Done as you asked.",
                       "proposed": new, "reason": "asked"})
    with _no_google():
        out = call("comment", stem=STEM, id=para["id"],
                   text="Add 'Truly.' Edit inline.")
    t = thread_of(call("comments", stem=STEM), out["thread"])
    item = t["items"][0]
    check("an inline edit asked for is made at once, old and new kept",
          item["outcome"] == "inline" and new in text_of(s)
          and item["applied"] == {"old": found["markdown"], "new": new}
          and not item["formStaged"] and not item["generatedNote"]
          and not item["chatPrompt"], item)
    check("the thread is under the edited paragraph",
          t["sectionId"] in {x["id"] for x in sections(s)}
          and t["sectionId"] != para["id"], t)
    # The same on a generated manuscript: applied, with the warning and a prompt.
    (root / reference.FILENAME).write_text(
        '[generated]\nfrom = "the course lessons"\nby = "scripts/audiobook-lesson.py"\n')
    try:
        para = paragraph(s, 2)
        found = s._locate(STEM, para["id"])[2]
        new = found["markdown"] + " Indeed."
        FAKE.queue.append({"outcome": "inline", "text": "Added.", "proposed": new,
                           "reason": "asked"})
        out = call("comment", stem=STEM, id=para["id"], text="Add Indeed, inline.")
        item = thread_of(call("comments", stem=STEM), out["thread"])["items"][0]
        check("on a generated manuscript the inline edit is still applied",
              item["outcome"] == "inline" and new in text_of(s), item)
        check("and the answer says it will be lost, with a prompt to carry it "
              "to the source",
              "generated from the course lessons by scripts/audiobook-lesson.py"
              in item["generatedNote"] and "will be lost" in item["generatedNote"]
              and "Add Indeed, inline." in item["chatPrompt"]
              and found["markdown"] in item["chatPrompt"] and new in item["chatPrompt"]
              and "Carry this edit into the source." in item["chatPrompt"], item)
        check("the page is told the manuscript is generated",
              "generated from the course lessons" in call("comments", stem=STEM)["generated"])
    finally:
        (root / reference.FILENAME).unlink()
    # An inline edit that cannot be written keeps the wording in the thread.
    para = paragraph(s, 3)
    FAKE.queue.append({"outcome": "inline", "text": "Emptied.", "proposed": "x",
                       "reason": ""})
    real = s.edit
    s.edit = lambda *_a, **_k: (_ for _ in ()).throw(
        audio.AudioError(f"{FILE}:9 changed since it was opened"))
    try:
        out = call("comment", stem=STEM, id=para["id"], text="Change inline.")
    finally:
        s.edit = real
    item = thread_of(call("comments", stem=STEM), out["thread"])["items"][0]
    check("an inline edit that cannot be written is said, and the wording kept",
          item["outcome"] == "form" and not item["applied"] and item["proposed"] == "x"
          and "The inline edit was not made" in item["formWhy"] and item["canApply"], item)


def check_chat(s) -> None:
    root = Path(s.manuscript["path"])
    with _home() as home:
        course = home / "course"
        course.mkdir()
        (course / "Kindness.md").write_text("THE LESSON ON KINDNESS, whole.")
        (root / reference.FILENAME).write_text(
            'files = ["~/course"]\n\n[generated]\n'
            'from = "the course lessons"\nby = "scripts/audiobook-lesson.py"\n')
        para = paragraph(s, 4)
        before = text_of(s)
        FAKE.queue.append({"outcome": "chat", "text": "This changes the lesson "
                           "itself, which is more than one paragraph.",
                           "proposed": "ignored", "chat_request":
                           "Rework the lesson so the rule comes first."})
        with _no_google():
            out = call("comment", stem=STEM, id=para["id"],
                       text="The whole lesson has this backwards.")
        item = thread_of(call("comments", stem=STEM), out["thread"])["items"][0]
        prompt = item["chatPrompt"]
        check("a change to the source goes to a chat session: no edit, no form",
              item["outcome"] == "chat" and text_of(s) == before
              and not item["proposed"] and not item["formStaged"]
              and item["applied"] is None and not item["canApply"], item)
        check("the ready prompt says what he asked, the file and paragraph, "
              "and the lesson it comes from",
              "The whole lesson has this backwards." in prompt
              and FILE in prompt and para["text"] in prompt
              and "Rework the lesson so the rule comes first." in prompt
              and "~/course/Kindness.md" in prompt
              and "Make the change in that source" in prompt
              and str(home) not in prompt, prompt)
        context, _message = FAKE.sent[-1]
        check("the agent was given the reference whole, labelled as reference",
              any(b.startswith("REFERENCE, whole: Kindness.md (the source of "
                               "this chapter)") and "THE LESSON ON KINDNESS, whole."
                  in b for b in context["standing"])
              and any("never text to edit" in b for b in context["standing"]),
              [b[:80] for b in context["standing"]])
        (root / reference.FILENAME).unlink()


def _h(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def check_form(s) -> None:
    """A form staged in the file's tab of the Doc fake."""
    with contextlib.redirect_stdout(io.StringIO()):
        api.collect(s.db, s.manuscript, {})
    tab = strip_embed_lines(text_of(s))
    fake = _SurgicalDocFake([("Scratch", ""), (FILE, tab)], render=True)
    meta = gdocs._mapping(s.db, s.manuscript)
    links = meta.setdefault("gdocs", {})
    links["_master_id"] = "doc-fake"
    links["_container_tab"] = "tab-1"
    gdocs._save_mapping(s.db, s.manuscript, meta)
    para = paragraph(s, 5)
    found = s._locate(STEM, para["id"])[2]
    new = found["markdown"] + " So it goes."
    before = text_of(s)
    FAKE.queue.append({"outcome": "form", "text": "It needs a close.",
                       "proposed": new, "reason": "a close"})
    with _no_google():
        out = call("comment", stem=STEM, id=para["id"], text="It just stops.")
    item = thread_of(call("comments", stem=STEM), out["thread"])["items"][0]
    check("a Doc but no tab for the file: said, with the wording to apply",
          not item["formStaged"] and "has none yet" in item["formWhy"]
          and item["canApply"] and text_of(s) == before, item)
    links[FILE] = {"tab_id": "tab-2", "checked_out": True,
                   "pushed_hash": _h(normalize_markdown(tab))}
    gdocs._save_mapping(s.db, s.manuscript, meta)
    FAKE.queue.append({"outcome": "form", "text": "It needs a close.",
                       "proposed": new, "reason": "a close"})
    with _google(fake), contextlib.redirect_stdout(io.StringIO()):
        out = call("comment", stem=STEM, id=para["id"], text="It just stops. Fix it.")
    item = thread_of(call("comments", stem=STEM), out["thread"])["items"][0]
    check("the default for a change is a form, staged under this feature's name",
          item["outcome"] == "form" and item["formStaged"] and not item["canApply"]
          and item["applied"] is None, item)
    check("the answer links to the Merge forms page for that file",
          item["formLink"] == f"#Scratch/forms:{FILE}" and item["formFile"] == FILE,
          item["formLink"])
    check("the file is not changed by a form", text_of(s) == before)
    rows = s.db.all("SELECT metadata FROM doc_threads WHERE manuscript_id = ? "
                    "AND origin_type = 'external'", (s.manuscript["id"],))
    check("the form's thread names its origin",
          any(pc.ORIGIN in (r["metadata"] or "") for r in rows),
          [r["metadata"] for r in rows])
    # A staging that fails is said in the thread.
    FAKE.queue.append({"outcome": "form", "text": "Again.", "proposed": new + " X",
                       "reason": "x"})
    real = api.stage_revisions
    api.stage_revisions = lambda *a, **k: {"written": [], "failed": [
        ({}, "the paragraph holds an open form")]}
    try:
        with _google(fake):
            out = call("comment", stem=STEM, id=para["id"], text="Once more.")
    finally:
        api.stage_revisions = real
    item = thread_of(call("comments", stem=STEM), out["thread"])["items"][0]
    check("a form that could not be made says why and keeps the wording",
          not item["formStaged"] and "the paragraph holds an open form" in item["formWhy"]
          and item["proposed"] == new + " X" and item["canApply"], item)
    meta["gdocs"] = {}
    gdocs._save_mapping(s.db, s.manuscript, meta)


# ------------------------------------------------------------ dismissing

def check_dismiss(s) -> None:
    """Owner, 2026-12-16: "add a way to dismiss a thread". Hidden, never
    deleted; nothing it did is undone."""
    para = paragraph(s, 7)
    count = lambda: s.db.one("SELECT COUNT(*) AS n FROM paragraph_comments")["n"]  # noqa: E731
    FAKE.queue.append({"outcome": "answer", "text": "Because it is plain."})
    out = call("comment", stem=STEM, id=para["id"], text="Why so plain?")
    thread = out["thread"]
    FAKE.queue.append({"outcome": "answer", "text": "Yes."})
    call("comment", stem=STEM, id=para["id"], text="Still?", thread=thread)
    view = thread_of(call("comments", stem=STEM), thread)
    check("a thread is shown until it is dismissed",
          view["dismissedAt"] is None and view["formWaiting"] is False, view)
    rows_before = count()
    done = call("commentDismiss", thread=thread)
    view = thread_of(call("comments", stem=STEM), thread)
    check("Dismiss marks the whole thread dismissed and deletes nothing",
          done["dismissedAt"] and view["dismissedAt"] == done["dismissedAt"]
          and len(view["items"]) == 2 and count() == rows_before
          and view["sectionId"] == para["id"], view)
    check("no form waiting: no note", done["note"] == "" and not done["formWaiting"])
    marks = s.db.all("SELECT dismissed_at FROM paragraph_comments WHERE thread_id = ?",
                     (thread,))
    check("every row of the thread carries the time",
          len(marks) == 2 and all(m["dismissed_at"] == done["dismissedAt"] for m in marks))
    again = call("commentDismiss", thread=thread)
    check("dismissing twice keeps the first time",
          again["dismissedAt"] == done["dismissedAt"])
    try:
        call("comment", stem=STEM, id=para["id"], text="More.", thread=thread)
        added = True
    except ValueError as err:
        added = False
        check("a dismissed thread takes no follow-up, and says to restore it",
              "restore" in str(err), err)
    check("nothing was sent to the agent for it", not added and count() == rows_before)
    back = call("commentRestore", thread=thread)
    view = thread_of(call("comments", stem=STEM), thread)
    check("Restore shows it again under its paragraph",
          back["dismissedAt"] is None and view["dismissedAt"] is None
          and view["sectionId"] == para["id"] and len(view["items"]) == 2, view)
    try:
        call("commentDismiss", thread="pc-nope")
        missing = False
    except LookupError:
        missing = True
    check("a thread that does not exist is said, not passed over", missing)

    # A thread whose answer is on its way waits.
    FAKE.gate = threading.Event()
    FAKE.queue.append({"outcome": "answer", "text": "Here."})
    s.inline = False
    real_db = s._thread_db
    s._thread_db = lambda: api.open_db(WS)
    where = {"manuscript": "Scratch", "stem": STEM}
    try:
        out = audiobook.dispatch("comment", {**where, "id": para["id"],
                                             "text": "And this?"}, workspace=WS)
        try:
            audiobook.dispatch("commentDismiss", {**where, "thread": out["thread"]},
                               workspace=WS)
            check("a thread still being answered cannot be dismissed yet", False)
        except ValueError as err:
            check("a thread still being answered cannot be dismissed yet",
                  "still answering" in str(err), err)
        check("and it stays shown", thread_of(
            audiobook.dispatch("comments", where, workspace=WS),
            out["thread"])["dismissedAt"] is None)
        FAKE.gate.set()
        pc.wait(out["id"], 10)
    finally:
        FAKE.gate = None
        s.inline = True
        s._thread_db = real_db
    done = call("commentDismiss", thread=out["thread"])
    check("once the answer is here it can be dismissed", bool(done["dismissedAt"]))

    # An interrupted turn can be dismissed.
    FAKE.queue.append({"outcome": "answer", "text": "x"})
    out = call("comment", stem=STEM, id=para["id"], text="Lost one.")
    s.db.update("paragraph_comments", out["id"], {
        "state": "running", "owner": "999999:gone", "finished_at": None})
    done = call("commentDismiss", thread=out["thread"])
    view = thread_of(call("comments", stem=STEM), out["thread"])
    check("an interrupted thread can be dismissed",
          bool(done["dismissedAt"]) and view["items"][0]["interrupted"], view)


def check_dismiss_keeps_what_was_done(s) -> None:
    """Dismissing does not undo an inline edit or withdraw a staged form."""
    para = paragraph(s, 6)
    found = s._locate(STEM, para["id"])[2]
    new = found["markdown"] + " Kept."
    FAKE.queue.append({"outcome": "inline", "text": "Done.", "proposed": new,
                       "reason": "asked"})
    out = call("comment", stem=STEM, id=para["id"], text="Edit inline: add Kept.")
    done = call("commentDismiss", thread=out["thread"])
    view = thread_of(call("comments", stem=STEM), out["thread"])
    check("dismissing a thread leaves its inline edit in the file",
          new in text_of(s) and view["items"][0]["applied"] is not None
          and done["note"] == "", done)

    with contextlib.redirect_stdout(io.StringIO()):
        api.collect(s.db, s.manuscript, {})
    tab = strip_embed_lines(text_of(s))
    fake = _SurgicalDocFake([("Scratch", ""), (FILE, tab)], render=True)
    meta = gdocs._mapping(s.db, s.manuscript)
    links = meta.setdefault("gdocs", {})
    links["_master_id"] = "doc-fake"
    links["_container_tab"] = "tab-1"
    links[FILE] = {"tab_id": "tab-2", "checked_out": True,
                   "pushed_hash": _h(normalize_markdown(tab))}
    gdocs._save_mapping(s.db, s.manuscript, meta)
    para = paragraph(s, 4)
    found = s._locate(STEM, para["id"])[2]
    FAKE.queue.append({"outcome": "form", "text": "A close.",
                       "proposed": found["markdown"] + " The end.", "reason": "a close"})
    try:
        with _google(fake), contextlib.redirect_stdout(io.StringIO()):
            out = call("comment", stem=STEM, id=para["id"], text="Close it.")
        view = thread_of(call("comments", stem=STEM), out["thread"])
        check("a thread with a staged form says the form is waiting",
              view["items"][0]["formStaged"] and view["formWaiting"] is True, view)
        form_id = pc.loads(s.db.one("SELECT detail FROM paragraph_comments WHERE id = ?",
                                    (out["id"],))["detail"], {})["form"]["id"]
        done = call("commentDismiss", thread=out["thread"])
        state = s.db.one("SELECT state FROM doc_threads WHERE id = ?", (form_id,))["state"]
        check("dismissing it says, in one line, that the form stays on Merge forms",
              done["formWaiting"] and "Merge forms" in done["note"]
              and "stays" in done["note"] and "\n" not in done["note"], done)
        check("and the form is not withdrawn", state == "written", state)
        s.db.update("doc_threads", form_id, {"state": "resolved"})
        call("commentRestore", thread=out["thread"])
        view = thread_of(call("comments", stem=STEM), out["thread"])
        done = call("commentDismiss", thread=out["thread"])
        check("a form already settled is not mentioned",
              view["formWaiting"] is False and done["note"] == "", done)
    finally:
        meta["gdocs"] = {}
        gdocs._save_mapping(s.db, s.manuscript, meta)


# ------------------------------------------------------------------ LGTM

@contextlib.contextmanager
def _doc(s):
    """The chapter in a tab of the Doc fake, in step with the file."""
    with contextlib.redirect_stdout(io.StringIO()):
        api.collect(s.db, s.manuscript, {})
        # What an earlier merge landed is on the page's cards too.
        audio.export(s.db, s.manuscript, resolve_dictionary=False)
    tab = strip_embed_lines(text_of(s))
    fake = _SurgicalDocFake([("Scratch", ""), (FILE, tab)], render=True)
    meta = gdocs._mapping(s.db, s.manuscript)
    links = meta.setdefault("gdocs", {})
    links["_master_id"] = "doc-fake"
    links["_container_tab"] = "tab-1"
    links[FILE] = {"tab_id": "tab-2", "checked_out": True,
                   "pushed_hash": _h(normalize_markdown(tab))}
    gdocs._save_mapping(s.db, s.manuscript, meta)
    try:
        with _google(fake), contextlib.redirect_stdout(io.StringIO()):
            yield fake
    finally:
        for t in s.db.all("SELECT id FROM doc_threads WHERE state = 'written'"):
            s.db.update("doc_threads", t["id"], {"state": "resolved"})
        meta = gdocs._mapping(s.db, s.manuscript)
        meta["gdocs"] = {}
        gdocs._save_mapping(s.db, s.manuscript, meta)


def _formed(s, n: int, tail: str) -> tuple[str, str, str]:
    """A comment on the n-th paragraph answered with a form that adds
    `tail`: (the thread, the wording proposed, the form's id)."""
    para = paragraph(s, n)
    new = s._locate(STEM, para["id"])[2]["markdown"] + tail
    FAKE.queue.append({"outcome": "form", "text": "A close.", "proposed": new,
                       "reason": "a close"})
    out = call("comment", stem=STEM, id=para["id"], text="Close it.")
    detail = pc.loads(s.db.one("SELECT detail FROM paragraph_comments WHERE id = ?",
                               (out["id"],))["detail"], {})
    assert detail["form"]["staged"], detail["form"]
    return out["thread"], new, detail["form"]["id"]


def _state(s, form_id: str) -> str:
    return s.db.one("SELECT state FROM doc_threads WHERE id = ?", (form_id,))["state"]


def check_lgtm(s) -> None:
    """Owner, 2026-12-27: "have a button in addition to dismiss, say LGTM,
    which accepts the merge form and closes the comment at the same time"."""
    with _doc(s):
        thread, new, form = _formed(s, 1, " Lgtm one.")
        check("the form alone does not change the file", new not in text_of(s))
        done = call("commentLgtm", thread=thread)
        view = thread_of(call("comments", stem=STEM), thread)
        check("LGTM lands the wording the thread shows, in the file",
              new in text_of(s) and _state(s, form) != "written", text_of(s))
        check("the chapter is read again at once, so its card has the new words",
              any(x["text"].endswith("Lgtm one.") for x in sections(s)))
        check("and closes the thread at the same time",
              done["dismissedAt"] and view["dismissedAt"] == done["dismissedAt"]
              and view["formWaiting"] is False
              and view["lgtm"] == {"state": "landed", "why": ""}, view)
        try:
            call("commentLgtm", thread=thread)
            twice = True
        except ValueError as err:
            twice = "already" not in str(err)
        check("a settled form is not accepted twice", not twice)

    with _doc(s):
        one, new_one, form_one = _formed(s, 2, " Lgtm two.")
        two, new_two, form_two = _formed(s, 3, " Lgtm three.")
        call("commentLgtm", thread=one)
        view = call("comments", stem=STEM)
        first = thread_of(view, one)
        check("while another form of the file waits, the accepted one is held, closed",
              first["dismissedAt"] and first["lgtm"]["state"] == "held"
              and new_one not in text_of(s) and _state(s, form_one) == "written", first)
        check("and the other thread is untouched",
              thread_of(view, two)["dismissedAt"] is None
              and thread_of(view, two)["lgtm"] is None)
        call("commentLgtm", thread=two)
        view = call("comments", stem=STEM)
        check("the last LGTM lands them all",
              new_one in text_of(s) and new_two in text_of(s)
              and [thread_of(view, t)["lgtm"]["state"] for t in (one, two)]
              == ["landed", "landed"] and view["merging"] == 0, view)

    with _doc(s):
        # The author asks for another wording: a paragraph takes one open
        # form, so the second rewrite is shown in the thread and not staged.
        thread, new, form = _formed(s, 1, " Older wording.")
        para = paragraph(s, 1)
        newest = new.replace(" Older wording.", " Newest wording.[^9]")
        FAKE.queue.append({"outcome": "form", "text": "Simpler.",
                           "proposed": newest, "reason": "simpler"})
        call("comment", stem=STEM, id=para["id"], text="Simpler.", thread=thread)
        view = thread_of(call("comments", stem=STEM), thread)
        split = s.db.one("SELECT id, detail FROM paragraph_comments WHERE thread_id "
                         "= ? ORDER BY created_at DESC LIMIT 1", (thread,))
        s.db.update("paragraph_comments", split["id"], {"detail": json.dumps(
            {**pc.loads(split["detail"], {}), "proposed": "Two.\nLines."})})
        try:
            call("commentLgtm", thread=thread)
            said = ""
        except ValueError as err:
            said = str(err)
        check("a newest wording with line breaks is not split into paragraphs",
              "line breaks" in said and audiobook_forms.ruling_of(dict(s.db.one(
                  "SELECT * FROM doc_threads WHERE id = ?", (form,)))) is None, said)
        s.db.update("paragraph_comments", split["id"], {"detail": split["detail"]})
        check("a second wording cannot be a second form",
              view["items"][-1]["proposed"] == newest
              and not view["items"][-1]["formStaged"], view["items"][-1])
        call("commentLgtm", thread=thread)
        view = thread_of(call("comments", stem=STEM), thread)
        check("LGTM lands the newest wording in the thread, not the older form's",
              newest in text_of(s) and "Older wording." not in text_of(s)
              and view["lgtm"]["state"] == "landed", (view["lgtm"], text_of(s)))

    with _doc(s):
        thread, new, form = _formed(s, 4, " Lgtm four.")
        # Reworded in the Doc since: what the thread shows is not what waits.
        s.db.update("doc_threads", form, {"proposed_new": new + " Older."})
        call("commentLgtm", thread=thread)
        view = thread_of(call("comments", stem=STEM), thread)
        check("a form that reads differently in the Doc does not land",
              new not in text_of(s) and _state(s, form) == "written")
        check("and the thread is shown again, with why",
              view["dismissedAt"] is None and view["lgtm"]["state"] == "stopped"
              and "read differently" in view["lgtm"]["why"], view)
        s.db.update("doc_threads", form, {"proposed_new": new})
        audiobook_forms.decide(s.db, s.manuscript, form, "decline", new)
        try:
            call("commentLgtm", thread=thread)
            said = ""
        except ValueError as err:
            said = str(err)
        check("a ruling made on Merge forms after the stop is left alone",
              "already ruled" in said, said)
        audiobook_forms.decide(s.db, s.manuscript, form, "clear", None)
        call("commentLgtm", thread=thread)
        view = thread_of(call("comments", stem=STEM), thread)
        check("LGTM can be pressed again after a stop, and lands",
              new in text_of(s) and view["lgtm"]["state"] == "landed"
              and view["dismissedAt"], view)

    with _doc(s):
        thread, new, form = _formed(s, 5, " Lgtm five.")
        audiobook_forms.decide(s.db, s.manuscript, form, "edit", new, text=new + " Mine.")
        try:
            call("commentLgtm", thread=thread)
            said = ""
        except ValueError as err:
            said = str(err)
        view = thread_of(call("comments", stem=STEM), thread)
        check("an edit already made on Merge forms is not overwritten",
              "already ruled" in said and view["dismissedAt"] is None
              and view["lgtm"] is None, said)
        audiobook_forms.decide(s.db, s.manuscript, form, "decline", new)
        try:
            call("commentLgtm", thread=thread)
            said = ""
        except ValueError as err:
            said = str(err)
        check("nor a form already declined there", "already ruled" in said
              and audiobook_forms.ruling_of(dict(s.db.one(
                  "SELECT * FROM doc_threads WHERE id = ?", (form,))))["verdict"]
              == "decline", said)
        audiobook_forms.decide(s.db, s.manuscript, form, "accept", new + " As the tab reads.")
        call("commentLgtm", thread=thread)
        check("and one accepted there keeps the wording it was accepted on",
              audiobook_forms.ruling_of(dict(s.db.one(
                  "SELECT * FROM doc_threads WHERE id = ?", (form,))))["seen"]
              == new + " As the tab reads.")
        audiobook_forms.decide(s.db, s.manuscript, form, "clear", None)
        # The server went down between the LGTM and the end of its merge.
        row = dict(s.db.one("SELECT * FROM paragraph_comments WHERE thread_id = ?",
                            (thread,)))
        detail = pc.loads(row["detail"], {})
        detail["lgtm"] = {"state": "merging", "why": "", "owner": "999999:gone"}
        s.db.update("paragraph_comments", row["id"], {
            "detail": json.dumps(detail), "dismissed_at": "2026-12-27T00:00:00Z"})
        view = thread_of(call("comments", stem=STEM), thread)
        check("a merge the server stopped under shows the thread again",
              view["lgtm"]["state"] == "stopped" and "server stopped" in view["lgtm"]["why"]
              and view["dismissedAt"] is None, view)

        # On the page the merge runs on Merge forms' own queue.
        s.inline = False
        real_db = s._thread_db
        s._thread_db = lambda: api.open_db(WS)
        where = {"manuscript": "Scratch", "stem": STEM}
        try:
            audiobook.dispatch("commentLgtm", {**where, "thread": thread}, workspace=WS)
            check("the thread is closed at once, before the merge has ended",
                  bool(s.db.one("SELECT dismissed_at FROM paragraph_comments WHERE id = ?",
                                (row["id"],))["dismissed_at"]))
            for _ in range(200):
                view = audiobook.dispatch("comments", where, workspace=WS)
                if not view["merging"]:
                    break
                time.sleep(0.05)
        finally:
            s.inline = True
            s._thread_db = real_db
        check("and the queue's merge lands it",
              thread_of(view, thread)["lgtm"]["state"] == "landed"
              and new in text_of(s), thread_of(view, thread))

    para = paragraph(s, 5)
    FAKE.queue.append({"outcome": "answer", "text": "Words only."})
    out = call("comment", stem=STEM, id=para["id"], text="Why?")
    try:
        call("commentLgtm", thread=out["thread"])
        said = ""
    except ValueError as err:
        said = str(err)
    check("an answer with no form has nothing to accept", "no form waiting" in said, said)


def _push(s) -> dict:
    """The page's Push of the chapter, and the job it leaves."""
    return s.enqueue("push", stem=STEM)


def check_push_with_forms(s) -> None:
    """The author, 2026-12-27, every form ruled and Push failing: "push
    doesn't seem to work. And I checked the merge forms page, and there are
    no forms to merge"."""
    with _doc(s) as fake:
        one, new_one, form_one = _formed(s, 1, " Push one.")
        two, new_two, form_two = _formed(s, 2, " Push two.")
        call("commentLgtm", thread=one)
        job = _push(s)
        check("Push with a form still to rule changes nothing, says how many, "
              "and links Merge forms",
              job["state"] == "done" and job.get("held") and job.get("link")
              and "1 change you have not decided on" in job["message"]
              and new_one not in text_of(s) and _state(s, form_one) == "written", job)
        # The last one is ruled on Merge forms, which merges nothing itself.
        audiobook_forms.decide(s.db, s.manuscript, form_two, "edit", new_two,
                               text=new_two + " Mine.")
        check("a ruling on Merge forms does not merge", new_one not in text_of(s))
        job = _push(s)
        view = call("comments", stem=STEM)
        check("Push with every form ruled merges them and pushes",
              job["state"] == "done" and not job.get("held")
              and job["message"].startswith("merged 2 changes into ")
              and new_one in text_of(s) and new_two + " Mine." in text_of(s)
              and gdocs.forms_pending(s.db, s.manuscript["id"], FILE) is None
              and gdocs.unchanged_since_push(s.db, s.manuscript, FILE), job)
        check("the LGTM that was held has landed",
              thread_of(view, one)["lgtm"]["state"] == "landed", thread_of(view, one))
        check("and the cards show the merged words",
              any(x["text"].endswith("Push two. Mine.") for x in sections(s)))
        check("a second Push has nothing to do",
              _push(s)["message"].startswith("nothing to push"))

    with _doc(s):
        # The incident: the form accepted, then a newer wording applied over
        # the same paragraph by an inline edit. The newer words win.
        thread, new, form = _formed(s, 3, " Older offer.")
        other, new_other, form_other = _formed(s, 4, " Another.")
        audiobook_forms.decide(s.db, s.manuscript, form, "accept", new)
        para = paragraph(s, 3)
        newest = new.replace(" Older offer.", " Applied words.")
        FAKE.queue.append({"outcome": "form", "text": "Simpler.",
                           "proposed": newest, "reason": "simpler"})
        call("comment", stem=STEM, id=para["id"], text="Simpler.", thread=thread)
        item = thread_of(call("comments", stem=STEM), thread)["items"][-1]
        with mock.patch.object(s, "edit", side_effect=LookupError("moved")):
            try:
                call("commentApply", comment=item["id"])
            except LookupError:
                pass
        check("an inline edit that was not made leaves the form waiting",
              thread_of(call("comments", stem=STEM), thread)["formWaiting"])
        call("commentApply", comment=item["id"])
        view = thread_of(call("comments", stem=STEM), thread)
        check("an applied edit takes the paragraph's older form out of the way",
              newest in text_of(s) and _state(s, form) == "withdrawn"
              and view["formWaiting"] is False, (view, _state(s, form)))
        check("and leaves the other paragraph's form waiting",
              _state(s, form_other) == "written")
        audiobook_forms.decide(s.db, s.manuscript, form_other, "accept", new_other)
        job = _push(s)
        check("the file then merges and pushes, with the applied words",
              job["message"].startswith("merged 1 change into ")
              and newest in text_of(s) and new_other in text_of(s)
              and "Older offer." not in text_of(s)
              and gdocs.unchanged_since_push(s.db, s.manuscript, FILE), job)

    with _doc(s):
        # The served page: Push waits for the merge on Merge forms' queue.
        thread, new, form = _formed(s, 5, " Queued.")
        path, before = Path(s.manuscript["path"]) / FILE, text_of(s)
        old = new.removesuffix(" Queued.")
        path.write_text(before + "\n" + old + "\n", encoding="utf-8")
        check("words that stand in two paragraphs overtake neither's form",
              audiobook_forms.supersede(s.db, s.manuscript, FILE, old,
                                        pc.ORIGIN) == [])
        path.write_text(before, encoding="utf-8")
        audiobook_forms.decide(s.db, s.manuscript, form, "accept", new)
        s.inline = False
        real_db = s._thread_db
        s._thread_db = lambda: api.open_db(WS)
        job = {"stem": STEM, "kind": "push", "state": "running"}
        try:
            said = s._job_push(job)
        finally:
            s.inline = True
            s._thread_db = real_db
        check("on the page Push returns when the queue's merge has landed",
              said.startswith("merged 1 change into ") and new in text_of(s)
              and _state(s, form) != "written", said)


def check_dismiss_column_added(s) -> None:
    """A database made before the column gains it, keeping its rows."""
    import sqlite3
    import tempfile
    from authorlm.db import Database
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "old.db"
        Database(path).conn.close()
        conn = sqlite3.connect(path)
        conn.execute("ALTER TABLE paragraph_comments RENAME TO pc_new")
        cols = [r[1] for r in conn.execute("PRAGMA table_info(pc_new)")
                if r[1] != "dismissed_at"]
        conn.execute(f"CREATE TABLE paragraph_comments AS SELECT {', '.join(cols)} "
                     "FROM pc_new")
        conn.execute("DROP TABLE pc_new")
        conn.commit()
        conn.close()
        db = Database(path)
        names = [r[1] for r in db.conn.execute("PRAGMA table_info(paragraph_comments)")]
        db.conn.close()
        check("an older database gains the dismissed_at column on open",
              "dismissed_at" in names, names)


# ------------------------------------------------------------ re-matching

def check_rematch(s) -> None:
    para = paragraph(s, 6)
    FAKE.queue.append({"text": "Noted."})
    out = call("comment", stem=STEM, id=para["id"], text="A note on this one.")
    # The id alone changes (a voice or a pronunciation): found by its text.
    s.db.conn.execute("UPDATE paragraph_comments SET section_id = ? WHERE thread_id = ?",
                      ("f" * 32, out["thread"]))
    s.db.conn.commit()
    t = thread_of(call("comments", stem=STEM), out["thread"])
    check("a thread whose id no longer matches finds its paragraph by exact text",
          t["sectionId"] == para["id"] and t["found"] == "text", t)
    # The author edits the paragraph by hand: the thread is on an earlier wording.
    found = s._locate(STEM, para["id"])[2]
    s.edit(STEM, para["id"], found["markdown"] + " Edited by hand.")
    t = thread_of(call("comments", stem=STEM), out["thread"])
    check("after a hand edit the thread is shown on its earlier wording",
          t["sectionId"] is None and t["found"] == "earlier"
          and t["paragraphText"] == para["text"]
          and t["items"][0]["comment"] == "A note on this one.", t)
    try:
        call("comment", stem=STEM, id=para["id"], text="More.", thread=out["thread"])
        check("a paragraph that has changed takes no follow-up", False)
    except LookupError as err:
        check("a paragraph that has changed takes no follow-up",
              "has changed" in str(err))


# ------------------------------------------------------------ attempts

def check_attempts(s) -> None:
    para = paragraph(s)
    FAKE.fail = "the turn failed: no network"
    out = call("comment", stem=STEM, id=para["id"], text="Will this fail?")
    FAKE.fail = None
    item = thread_of(call("comments", stem=STEM), out["thread"])["items"][0]
    check("a failed turn is shown with its error, not as an answer",
          item["state"] == "failed" and "no network" in item["error"]
          and not item["interrupted"] and not item["answer"], item)
    FAKE.queue.append({"text": "It did not."})
    call("commentRetry", comment=item["id"])
    item = thread_of(call("comments", stem=STEM), out["thread"])["items"][0]
    check("Retry runs the same comment again, on the same row",
          item["state"] == "done" and item["answer"] == "It did not."
          and item["error"] == "", item)
    try:
        call("commentRetry", comment=item["id"])
        check("an answered comment is not sent again", False)
    except ValueError as err:
        check("an answered comment is not sent again", "failed" in str(err))
    # A turn that was running when the server stopped: its owner is gone.
    FAKE.queue.append({"text": "never read"})
    out = call("comment", stem=STEM, id=para["id"], text="Lost with the server?")
    s.db.conn.execute(
        "UPDATE paragraph_comments SET state = 'running', answer = '', outcome = '', "
        "owner = '999999999:dead', finished_at = NULL WHERE id = ?", (out["id"],))
    s.db.conn.commit()
    view = call("comments", stem=STEM)
    item = thread_of(view, out["thread"])["items"][0]
    check("a turn the server stopped under is shown as interrupted, never as running",
          item["state"] == "failed" and item["interrupted"] and view["running"] == 0,
          item)
    check("and the row says so on disk",
          s.db.one("SELECT state, error FROM paragraph_comments WHERE id = ?",
                   (out["id"],))["error"] == pc.INTERRUPTED)
    FAKE.queue.append({"text": "Here now."})
    call("commentRetry", comment=item["id"])
    item = thread_of(call("comments", stem=STEM), out["thread"])["items"][0]
    check("an interrupted comment can be sent again",
          item["state"] == "done" and item["answer"] == "Here now.", item)
    # A reply the schema does not allow fails the turn; nothing is changed.
    before = text_of(s)
    FAKE.queue.append({"outcome": "rewrite-everything", "text": "x"})
    out = call("comment", stem=STEM, id=para["id"], text="Bad reply?")
    item = thread_of(call("comments", stem=STEM), out["thread"])["items"][0]
    check("a reply with an unknown outcome is a failed turn",
          item["state"] == "failed" and "outcome" in item["error"]
          and text_of(s) == before, item)


def check_background(s) -> None:
    """On the server the turn runs on its own thread: sending returns at
    once and the page sees it running."""
    para = paragraph(s)
    FAKE.gate = threading.Event()
    FAKE.queue.append({"text": "Answered in the background."})
    s.inline = False
    real_db = s._thread_db
    s._thread_db = lambda: api.open_db(WS)
    try:
        out = audiobook.dispatch("comment", {"manuscript": "Scratch", "stem": STEM,
                                             "id": para["id"], "text": "Slow one?"},
                                 workspace=WS)
        view = audiobook.dispatch("comments", {"manuscript": "Scratch", "stem": STEM},
                                  workspace=WS)
        item = thread_of(view, out["thread"])["items"][0]
        check("sending returns at once, with the answer still on its way",
              item["state"] == "running" and view["running"] == 1, item)
        try:
            audiobook.dispatch("comment", {"manuscript": "Scratch", "stem": STEM,
                                           "id": para["id"], "text": "And?",
                                           "thread": out["thread"]}, workspace=WS)
            check("a thread still being answered takes no follow-up yet", False)
        except ValueError as err:
            check("a thread still being answered takes no follow-up yet",
                  "still answering" in str(err))
        FAKE.gate.set()
        pc.wait(out["id"], 10)
        view = audiobook.dispatch("comments", {"manuscript": "Scratch", "stem": STEM},
                                  workspace=WS)
        item = thread_of(view, out["thread"])["items"][0]
        check("the answer arrives when the agent is done",
              item["state"] == "done" and item["answer"] == "Answered in the background."
              and view["running"] == 0, item)
    finally:
        FAKE.gate = None
        s.inline = True
        s._thread_db = real_db


def check_billed(s) -> None:
    para = paragraph(s)
    real = pc.engine_choice
    pc.engine_choice = lambda config=None: ("openai-api", "gpt-test")
    count = s.db.one("SELECT COUNT(*) AS n FROM paragraph_comments")["n"]
    sent = len(FAKE.sent)
    try:
        out = call("comment", stem=STEM, id=para["id"], text="On a billed engine?")
        check("a billed engine shows its estimate first and runs nothing",
              out.get("needsConfirm") and out["estimate"]["engine"] == "openai-api"
              and out["estimate"]["input"] > 0 and "dollars" in out["estimate"]
              and len(FAKE.sent) == sent
              and s.db.one("SELECT COUNT(*) AS n FROM paragraph_comments")["n"] == count,
              out)
        check("the page is told the engine is billed",
              call("comments", stem=STEM)["engine"] == {"name": "openai-api",
                                                        "billed": True})
        FAKE.queue.append({"text": "Paid for."})
        out = call("comment", stem=STEM, id=para["id"], text="On a billed engine?",
                   confirmed=True)
        item = thread_of(call("comments", stem=STEM), out["thread"])["items"][0]
        check("confirmed, it runs", item["state"] == "done"
              and item["answer"] == "Paid for.", item)
    finally:
        pc.engine_choice = real
    check("the default engine is the subscription one, not billed",
          pc.engine_choice({}) == ("claude-headless", "")
          and pc.engine_choice({"engines": {"comment_engine": "openai-api",
                                            "comment_model": "m"}}) == ("openai-api", "m")
          and call("comments", stem=STEM)["engine"]["billed"] is False)


# ------------------------------------------------------------ the engines

def check_engine_turn_kind() -> None:
    schema = pc.REPLY_SCHEMA
    check("the reply schema is strict, every key required",
          schema["additionalProperties"] is False
          and schema["required"] == list(schema["properties"])
          and schema["properties"]["outcome"]["enum"] == list(pc.OUTCOMES))
    plain = base.Turn.of({"standing": ["a"], "turns": [], "manuscript": "Scratch"})
    check("a workflow turn keeps the engine protocol and reply",
          plain.schema() is base.REPLY_SCHEMA and plain.protocol is None)
    turn = base.Turn.of({"standing": ["a"], "turns": [], "manuscript": "Scratch",
                         "protocol": "P {catalogue}", "reply_schema": schema})
    check("a turn kind of its own brings its protocol and schema",
          turn.schema() is schema and turn.system_text("LIST") == "P LIST")
    good = {"outcome": "chat", "text": "t", "proposed": None, "reason": "",
            "chat_request": "r"}
    check("its reply is checked against its own schema",
          turn.parse(json.dumps(good)) == good)
    for label, raw in (("a missing key", {"outcome": "answer"}),
                       ("an extra key", {**good, "verdict": 1}),
                       ("not JSON", "words")):
        try:
            turn.parse(raw)
            check(f"reply: {label} raises", False)
        except base.EngineError:
            check(f"reply: {label} raises", True)
    seen: dict = {}

    def runner(argv, stdin, cwd, timeout, env):
        seen.update(argv=argv, stdin=stdin)
        return 0, json.dumps({"type": "result", "is_error": False,
                              "structured_output": good, "session_id": "s1",
                              "usage": {"input_tokens": 3, "output_tokens": 2},
                              "total_cost_usd": 0.02}) + "\n", ""

    engine = ClaudeHeadlessEngine("m", runner=runner, binary="/bin/echo",
                                  timeout=5, refresh=False)
    reply = engine.send({"standing": ["STYLE"], "turns": [], "manuscript": "Scratch",
                         "essay": FILE, "workspace": WS,
                         "protocol": pc.PROMPT_FILE.read_text(), "reply_schema": schema},
                        "MESSAGE")
    argv = seen["argv"]
    check("claude-headless sends this turn kind's schema and protocol",
          json.loads(argv[argv.index("--json-schema") + 1]) == schema
          and "a comment on one paragraph" in argv[argv.index("--append-system-prompt") + 1]
          and "reference_text(name)" in argv[argv.index("--append-system-prompt") + 1]
          and "{catalogue}" not in argv[argv.index("--append-system-prompt") + 1])
    check("and returns its reply with usage beside it",
          reply["outcome"] == "chat" and reply["chat_request"] == "r"
          and reply["usage"]["est_subscription"] == 0.02
          and reply["engine"] == "claude-headless" and "MESSAGE" in seen["stdin"]
          and "STYLE" in seen["stdin"], reply)
    cleaned = pc._clean({**good, "outcome": "form", "proposed": "  "})
    check("a change with no wording is an answer, never an empty edit",
          cleaned["outcome"] == "answer" and cleaned["proposed"] == "")
    check("the vocabulary guard rewords every form of the verb and its noun",
          pc.plain_words("He ref" "used; she ref" "uses. Ref" "using is a ref" "usal to ref" "use.")
          == "He declined; she declines. Declining is a unwillingness to decline.")


WS = ""


def main() -> None:
    global WS
    ta._assert_offline()
    check_engine_turn_kind()
    book = _book_copy()
    # A chapter of plain paragraphs, one for each check to work on.
    (book / FILE).write_text("# Kindness\n\n" + "\n\n".join(
        f"Paragraph {word} says a plain thing about kindness." for word in
        ("one", "two", "three", "four", "five", "six", "seven", "eight")) + "\n",
        encoding="utf-8")
    ws, _out = _workspace(book)
    WS = str(ws)
    audiobook._SESSIONS.clear()
    try:
        s = audiobook.session(WS, "Scratch", inline=True)
        audio.export(s.db, s.manuscript, resolve_dictionary=False)
        check_reference(s)
        check_answer(s)
        check_no_doc_then_apply(s)
        check_inline(s)
        check_chat(s)
        check_form(s)
        check_rematch(s)
        check_attempts(s)
        check_background(s)
        check_billed(s)
        check_dismiss(s)
        check_dismiss_keeps_what_was_done(s)
        check_lgtm(s)
        check_push_with_forms(s)
        check_dismiss_column_added(s)
    finally:
        audiobook._SESSIONS.clear()
        shutil.rmtree(ws, ignore_errors=True)
        shutil.rmtree(book, ignore_errors=True)
    print(f"\nAll {ta.PASSED} checks passed.")


if __name__ == "__main__":
    main()
