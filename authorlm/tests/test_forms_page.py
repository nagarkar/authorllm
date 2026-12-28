"""The Merge forms page (`forms_page.dispatch`, `/api/forms`): every open
outside revision listed as the Doc holds it, ruled on the page, and merged
one file at a time.

Source: the owner's ask of 2026-11-10 (one place to rule on and merge every
open external form), and that day's failures, each pinned here:
  - a file changed both locally and in its tab: no forced pull (it drops
    local edits), no push over it; the page shows the `doc diff` sides;
  - staging pulled a stale tab over the local file and reverted another
    session's accepted edits: an older text in the tab is never pulled;
  - `![](_illustrations/...)` lines must never leave the local file.

Hermetic: Google is the `_SurgicalDocFake` from test_passes.py (which pins
config, .env and the model client away from the real ones on import); no
network, no model.
Run: python3 tests/test_forms_page.py
"""
from __future__ import annotations

import contextlib
from unittest import mock
import hashlib
import io
import json
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

from test_passes import (DOC_ESSAY, _ALPHA_OLD, _GAMMA_NEW,  # noqa: E402
                         _GAMMA_OLD, _doc_run, _lens_forms_out,
                         _SurgicalDocFake)

from authorlm import api, audiobook, forms_page, gdocs  # noqa: E402
from authorlm.cli import main as cli_main  # noqa: E402
from authorlm.normalize import normalize_markdown  # noqa: E402
from authorlm.revisions import strip_embed_lines  # noqa: E402

PASSED = 0


def check(label: str, condition: bool, context: object = "") -> None:
    global PASSED
    assert condition, f"FAIL: {label}\n{context}"
    PASSED += 1
    print(f"  ok: {label}")


def _h(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:16]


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
    """Any Google call fails the test."""
    def boom(*_a, **_k):
        raise AssertionError("a Google service was asked for")
    saved = (gdocs.get_service, gdocs.get_docs_service)
    gdocs.get_service = gdocs.get_docs_service = boom
    try:
        yield
    finally:
        gdocs.get_service, gdocs.get_docs_service = saved


ESSAY = ("# Topic\n\n"
         "Alpha stays as it is.\n\n"
         "Beta is to be replaced.\n\n"
         "Gamma is to be reworded.\n\n"
         "Delta closes the essay.\n")

REVISIONS = [
    {"old": "Alpha stays", "new": "Alpha moves", "note": "r-alpha"},
    {"old": "Beta is to be replaced.", "new": "Beta, replaced.",
     "note": "r-beta"},
    {"old": "Gamma is to be reworded.", "new": "Gamma, as proposed.",
     "note": "r-gamma"},
    {"old": "", "new": "Epsilon is added after Delta.", "note": "r-add",
     "anchor_paragraph": 5},
]


def _staged(root: Path, name: str, essay: str = ESSAY, revisions=None):
    """A manuscript whose solo.md was pushed as ESSAY (collected, so the
    base is a version snapshot) and has REVISIONS staged in its tab by
    the outside caller 'harvest'."""
    ws = root / name
    ms = ws / "book"
    ms.mkdir(parents=True)
    (ms / "solo.md").write_text(essay)
    (ms / "_illustrations").mkdir()
    (ms / "_illustrations" / "a-gem-0000-01.png").write_bytes(b"png")
    with contextlib.redirect_stdout(io.StringIO()):
        cli_main(["--workspace", str(ws), "init", "--name", "book",
                  "--path", str(ms), "--extraction", "off"])
    db = api.open_db(str(ws))
    manuscript = api.get_manuscript(db)
    with contextlib.redirect_stdout(io.StringIO()):
        api.collect(db, manuscript, {})
    tab = strip_embed_lines(essay)
    fake = _SurgicalDocFake([("book", ""), ("solo.md", tab)], render=True)
    meta = gdocs._mapping(db, manuscript)
    links = meta.setdefault("gdocs", {})
    links["_master_id"] = "doc-fake"
    links["_container_tab"] = "tab-1"
    links["solo.md"] = {"tab_id": "tab-2", "checked_out": True,
                        "pushed_hash": _h(normalize_markdown(tab))}
    gdocs._save_mapping(db, manuscript, meta)
    with _google(fake), contextlib.redirect_stdout(io.StringIO()):
        out = api.stage_revisions(db, manuscript, "solo.md",
                                  revisions or REVISIONS, "harvest", fake, fake)
    assert len(out["written"]) == len(revisions or REVISIONS), out
    # The page's session, without its worker threads.
    audiobook._SESSIONS.pop((str(ws), "book"), None)
    audiobook.session(str(ws), "book", inline=True)
    return ws, db, manuscript, ms, fake


def _call(ws: Path, fake, method: str, **params) -> dict:
    with _google(fake), contextlib.redirect_stdout(io.StringIO()):
        return forms_page.dispatch(method, {"manuscript": "book", **params},
                                   workspace=str(ws))


def _by_note(listing: dict) -> dict[str, dict]:
    return {f["note"]: f for g in listing["files"] for f in g["forms"]}


def _rule_all(ws: Path, fake, rulings: dict[str, tuple[str, str | None]]):
    forms = _by_note(_call(ws, fake, "list"))
    for note, (verdict, text) in rulings.items():
        r = _call(ws, fake, "decide", id=forms[note]["id"], verdict=verdict,
                  seen=forms[note]["current"], text=text)
        assert "error" not in r, r


def _open(db, manuscript) -> int:
    return db.one("SELECT COUNT(*) AS n FROM doc_threads WHERE "
                  "manuscript_id = ? AND state = 'written'",
                  (manuscript["id"],))["n"]


# ----------------------------------------------------------- api helpers

def rulings_on_marked_text(_root: Path) -> None:
    print("api.pair_external_forms / rule_forms_in_marked:")
    marked = ("# T\n\n"
              "~~<<Same old.>>~~{{First new.}} and ~~<<Same old.>>~~"
              "{{Second new.}}\n\n"
              "Anchor paragraph.\n\n"
              "{{A wholly new paragraph.}}\n")
    threads = [
        {"id": "a", "proposed_old": "Same old.", "proposed_new": "First new."},
        {"id": "b", "proposed_old": "Same old.", "proposed_new": "Second new."},
        {"id": "c", "proposed_old": "", "proposed_new": "A wholly new paragraph."},
        {"id": "gone", "proposed_old": "Not in the tab.", "proposed_new": "x"},
        {"id": "em", "proposed_old": "He mistaketh affliction",
         "proposed_new": "He mistaketh it"},
    ]
    marked += "\n~~<<*He mistaketh affliction*>>~~{{He mistaketh it}}*, and so.*\n"
    pairs = api.pair_external_forms(marked, threads)
    check("two forms on the same old text pair in staging order",
          pairs["a"]["new"] == "First new." and pairs["b"]["new"]
          == "Second new.", pairs)
    check("an old half the export wrapped in emphasis still pairs "
          "(SMSTTD nietzsche.md, 2026-11-10)",
          pairs.get("em", {}).get("old") == "*He mistaketh affliction*", pairs)
    check("an addition pairs with its own-line form; a missing one is absent",
          pairs["c"]["kind"] == "insert" and "gone" not in pairs, pairs)
    ruled, order = api.rule_forms_in_marked(
        marked, threads, {"a": "", "b": "Edited second.",
                          "c": "Nothing like the staged words at all."})
    check("each ruling becomes the form's green half, nothing else moves",
          "~~<<Same old.>>~~{{}} and ~~<<Same old.>>~~{{Edited second.}}"
          in ruled and "{{Nothing like the staged words at all.}}" in ruled
          and "Anchor paragraph." in ruled, ruled)
    check("a ruled addition keeps its pairing by place", order == {"c": 0},
          order)
    try:
        api.rule_forms_in_marked(marked, threads, {"gone": "y"})
        raised = False
    except ValueError:
        raised = True
    check("a ruling on a form gone from the tab lands nothing (raises)",
          raised)


# ------------------------------------------------------------------ list

def list_shows_the_doc_as_it_stands(root: Path) -> None:
    print("list:")
    ws, db, manuscript, ms, fake = _staged(root, "list-ws")
    fake.edit("tab-2", "{{Gamma, as proposed.}}", "{{Gamma, my words.}}")
    got = _call(ws, fake, "list")
    check("one file, its four forms counted", len(got["files"]) == 1
          and got["files"][0]["file"] == "solo.md"
          and got["files"][0]["count"] == 4 and got["total"] == 4, got)
    group = got["files"][0]
    check("the file links to its own tab of the master Doc",
          group["url"] == "https://docs.google.com/document/d/doc-fake/edit"
                          "?tab=tab-2", group["url"])
    forms = _by_note(got)
    check("each form carries its origin and note",
          all(f["origin"] == "harvest" for f in forms.values())
          and set(forms) == {"r-alpha", "r-beta", "r-gamma", "r-add"})
    gamma = forms["r-gamma"]
    check("the green half reads as the author left it in the Doc",
          gamma["current"] == "Gamma, my words."
          and gamma["proposed"] == "Gamma, as proposed."
          and gamma["edited_in_doc"] is True, gamma)
    alpha = forms["r-alpha"]
    check("a form inside a sentence shows the rest of its paragraph",
          alpha["prefix"] == "" and alpha["suffix"] == " as it is."
          and alpha["current"] == "Alpha moves", alpha)
    check("an addition shows the paragraph it follows",
          forms["r-add"]["kind"] == "insert"
          and forms["r-add"]["anchor"] == "Delta closes the essay.",
          forms["r-add"])
    check("the file says new forms go in beside these, not on their paragraphs",
          "beside them" in group["blocking"]
          and "4 open form" in group["blocking"], group["blocking"])
    check("every form waits for a ruling", group["undecided"] == 4)
    check("a card diffs the old text against the green half word by word",
          gamma["segments"] == [
              {"op": "equal", "text": "Gamma"},
              {"op": "delete", "text": " is to be reworded"},
              {"op": "insert", "text": ", my words"},
              {"op": "equal", "text": "."}], gamma["segments"])
    check("an addition carries no word diff", forms["r-add"]["segments"] == [])

    ws2 = root / "empty-ws"
    (ws2 / "book").mkdir(parents=True)
    (ws2 / "book" / "solo.md").write_text(ESSAY)
    with contextlib.redirect_stdout(io.StringIO()):
        cli_main(["--workspace", str(ws2), "init", "--name", "book",
                  "--path", str(ws2 / "book"), "--extraction", "off"])
    sess = audiobook.session(str(ws2), "book", inline=True)
    with _no_google():
        got = forms_page.dispatch("list", {"manuscript": "book"},
                                  workspace=str(ws2))
    check("no open forms: an empty list and no Google call",
          got["files"] == [] and got["total"] == 0, got)
    with _no_google(), mock.patch.object(
            type(sess), "_doc_services",
            return_value=({}, None, None)):
        r = forms_page.dispatch("merge", {"manuscript": "book",
                                          "file": "solo.md"},
                                workspace=str(ws2))
    check("merging a file with no open forms skips it, no Google call, "
          "and the message reads as no failure",
          r["stopped"] == "none" and "nothing to merge" in r["message"]
          and " not " not in f" {r['message']} ", r)
    src = (Path(__file__).resolve().parents[1] / "web" / "audiobook" / "src"
           / "MergeForms.tsx").read_text(encoding="utf-8")
    check("the page shows a skipped file as a neutral note, not a red "
          "failure, and leaves it out of the not-merged count",
          'r.stopped === "none"' in src
          and 'forms-result note' in src
          and "results.length - merged - nothing" in src)


def list_sorts_gone_forms_as_invalid(root: Path) -> None:
    """it-c4895c2ea86e: a form the tab no longer holds is invalid, not to
    rule; when the tab itself is not found, every form is."""
    print("list (invalid):")
    ws, db, manuscript, ms, fake = _staged(root, "list-gone-ws")
    fake.edit("tab-2", "<<Beta is to be replaced.>>{{Beta, replaced.}}",
              "Beta, replaced.")
    group = _call(ws, fake, "list")["files"][0]
    check("a form taken out of the tab is not found",
          _by_note({"files": [group]})["r-beta"]["found"] is False, group)
    check("it counts as invalid, not to rule",
          group["invalid"] == 1 and group["undecided"] == 3, group)

    ws, db, manuscript, ms, fake = _staged(root, "list-lost-ws")
    fake.tabs = [t for t in fake.tabs if t["id"] != "tab-2"]
    group = _call(ws, fake, "list")["files"][0]
    check("a tab not found makes every form invalid, none to rule",
          group["state"] == "missing" and group["invalid"] == 4
          and group["undecided"] == 0, group)


def list_is_in_reading_order(root: Path) -> None:
    """Forms come as they sit in the tab, not as they were staged; a form
    the tab no longer holds goes last; files come in toc.toml's order."""
    print("list (reading order):")
    ws, db, manuscript, ms, fake = _staged(
        root, "list-order-ws", revisions=list(reversed(REVISIONS)))
    staged = [t["note"] for t in
              forms_page.open_threads(db, manuscript)["solo.md"]]
    in_tab = ["r-alpha", "r-beta", "r-gamma", "r-add"]
    check("the forms were staged in another order than the tab's",
          staged != in_tab and sorted(staged) == sorted(in_tab), staged)
    notes = [f["note"] for f in _call(ws, fake, "list")["files"][0]["forms"]]
    check("a file's forms are listed as they sit in its tab",
          notes == in_tab, notes)
    for form in ("<<Alpha stays>>{{Alpha moves}}",
                 "<<Beta is to be replaced.>>{{Beta, replaced.}}"):
        fake.edit("tab-2", form, "Gone.")
    forms = _call(ws, fake, "list")["files"][0]["forms"]
    notes = [f["note"] for f in forms]
    gone = [n for n in staged if n in ("r-alpha", "r-beta")]
    check("forms the tab no longer holds come last, in staging order",
          notes == ["r-gamma", "r-add", *gone]
          and [f["found"] for f in forms] == [True, True, False, False],
          notes)
    check("staging order is as it was",
          [t["note"] for t in
           forms_page.open_threads(db, manuscript)["solo.md"]] == staged)

    # Three files: the table of contents reads zeta.md before alpha.md and
    # does not list mid.md (alphabetical would be alpha, mid, zeta).
    ws = root / "list-toc-ws"
    ms = ws / "book"
    ms.mkdir(parents=True)
    names = ["zeta.md", "alpha.md", "mid.md"]
    (ms / "toc.toml").write_text(
        '[[chapter]]\nfile = "zeta.md"\n\n[[chapter]]\nfile = "alpha.md"\n')
    for name in names:
        (ms / name).write_text(ESSAY)
    with contextlib.redirect_stdout(io.StringIO()):
        cli_main(["--workspace", str(ws), "init", "--name", "book",
                  "--path", str(ms), "--extraction", "off"])
    db = api.open_db(str(ws))
    manuscript = api.get_manuscript(db)
    with contextlib.redirect_stdout(io.StringIO()):
        api.collect(db, manuscript, {})
    fake = _SurgicalDocFake([("book", ""), *((n, ESSAY) for n in names)],
                            render=True)
    meta = gdocs._mapping(db, manuscript)
    links = meta.setdefault("gdocs", {})
    links["_master_id"] = "doc-fake"
    links["_container_tab"] = "tab-1"
    for i, name in enumerate(names, start=2):
        links[name] = {"tab_id": f"tab-{i}", "checked_out": True,
                       "pushed_hash": _h(normalize_markdown(ESSAY))}
    gdocs._save_mapping(db, manuscript, meta)
    for name in sorted(names):
        with _google(fake), contextlib.redirect_stdout(io.StringIO()):
            out = api.stage_revisions(db, manuscript, name, REVISIONS[:1],
                                      "harvest", fake, fake)
        assert len(out["written"]) == 1, out
    audiobook._SESSIONS.pop((str(ws), "book"), None)
    audiobook.session(str(ws), "book", inline=True)
    got = _call(ws, fake, "list")
    check("files come in the table of contents' order, a file it does not "
          "list last", [g["file"] for g in got["files"]] == names
          and all(g["count"] == 1 and g["invalid"] == 0
                  for g in got["files"]), got)

    # No listed file is an entry of the toc, and the toc mentions one of
    # them in a comment: the mention places nothing, both go alphabetically.
    (ms / "toc.toml").write_text(
        '# mid.md is still a draft\n[[chapter]]\nfile = "zeta.md"\n')
    check("a file the toc only mentions is not placed by the mention",
          forms_page._in_reading_order(ms, {"mid.md", "beta.md"})
          == ["beta.md", "mid.md"],
          forms_page._in_reading_order(ms, {"mid.md", "beta.md"}))


# ---------------------------------------------------------------- decide

def decide_holds_rulings(root: Path) -> None:
    print("decide:")
    ws, db, manuscript, ms, fake = _staged(root, "decide-ws")
    tab_before = fake.tab_text("solo.md")
    forms = _by_note(_call(ws, fake, "list"))
    beta = forms["r-beta"]
    r = _call(ws, fake, "decide", id=beta["id"], verdict="edit",
              seen=beta["current"], text="Beta, in my words.")
    check("an edit is held with the text and what was seen",
          r["ruling"]["verdict"] == "edit"
          and r["ruling"]["text"] == "Beta, in my words."
          and r["ruling"]["seen"] == "Beta, replaced.", r)
    check("a ruling touches neither the tab nor the file",
          fake.tab_text("solo.md") == tab_before
          and (ms / "solo.md").read_text() == ESSAY)
    again = _by_note(_call(ws, fake, "list"))["r-beta"]
    check("the list shows the held ruling",
          again["ruling"]["verdict"] == "edit", again)
    # The edit box holds the whole passage the card shows (2026-11-15: it
    # held only the span, so the author could not edit what was shown).
    alpha = forms["r-alpha"]
    check("the card shows the span inside its sentence",
          alpha["suffix"] == " as it is.", alpha)
    whole = alpha["prefix"] + "Alpha drifts" + alpha["suffix"]
    r = _call(ws, fake, "decide", id=alpha["id"], verdict="edit",
              seen=alpha["current"], text=whole,
              prefix=alpha["prefix"], suffix=alpha["suffix"])
    check("an edit of the whole passage holds the span's words alone",
          r["ruling"]["text"] == "Alpha drifts", (alpha, r))
    r = _call(ws, fake, "decide", id=alpha["id"], verdict="edit",
              seen=alpha["current"], text="Alpha drifts as it was.",
              prefix=alpha["prefix"], suffix=alpha["suffix"])
    check("an edit that changes words after the span widens the form to "
          "the whole passage",
          r["ruling"]["text"] == "Alpha drifts as it was."
          and r["ruling"]["context"] == {"head": "", "tail": " as it is."}, r)
    shown = _by_note(_call(ws, fake, "list"))["r-alpha"]
    check("a widened card diffs the whole old passage and drops its "
          "prefix and suffix",
          shown["widened"] and "".join(g["text"] for g in shown["segments"]
                                       if g["op"] != "insert")
          == "Alpha stays as it is.", shown)
    r = _call(ws, fake, "decide", id=alpha["id"], verdict="clear", seen=None)
    r = _call(ws, fake, "decide", id=beta["id"], verdict="edit",
              seen=beta["current"], text="Beta, in my words.")
    for label, text in (("an edit with form markers",
                         "Beta {{x}}"),):
        r = _call(ws, fake, "decide", id=beta["id"], verdict="edit",
                  seen=beta["current"], text=text)
        check(f"{label} is turned down with a reason", "error" in r, r)
    r = _call(ws, fake, "decide", id=beta["id"], verdict="maybe",
              seen=beta["current"])
    check("an unknown verdict is turned down", "error" in r, r)
    r = _call(ws, fake, "decide", id=beta["id"], verdict="clear", seen=None)
    check("clear takes the ruling back", r["ruling"] is None
          and _by_note(_call(ws, fake, "list"))["r-beta"]["ruling"] is None)

    r = _call(ws, fake, "merge", file="solo.md")
    check("merge with forms unruled stops, naming them",
          r["stopped"] == "undecided" and "4 form(s)" in r["message"]
          and "Beta is to be replaced." in r["message"], r)
    check("a stopped merge leaves the tab, the file and the threads",
          fake.tab_text("solo.md") == tab_before
          and (ms / "solo.md").read_text() == ESSAY
          and _open(db, manuscript) == 4)


# ----------------------------------------------------------------- merge

def widened_edit_lands(root: Path) -> None:
    print("merge, widened edit:")
    ws, db, manuscript, ms, fake = _staged(root, "widened-ws")
    forms = _by_note(_call(ws, fake, "list"))
    alpha = forms["r-alpha"]
    r = _call(ws, fake, "decide", id=alpha["id"], verdict="edit",
              seen=alpha["current"], text="Alpha drifts, as it was.",
              prefix=alpha["prefix"], suffix=alpha["suffix"])
    assert "error" not in r, r
    _rule_all(ws, fake, {"r-beta": ("accept", None),
                         "r-gamma": ("decline", None),
                         "r-add": ("decline", None)})
    r = _call(ws, fake, "merge", file="solo.md")
    text = (ms / "solo.md").read_text()
    check("a widened edit lands as the whole new passage, once, and pushes",
          r["stopped"] is None and r["pushed"] is True
          and "Alpha drifts, as it was.\n" in text
          and "as it is." not in text and text.count("Alpha") == 1, (r, text))
    check("the tab reads the widened passage after the push",
          "Alpha drifts, as it was." in fake.tab_text("solo.md")
          and "as it is." not in fake.tab_text("solo.md"),
          fake.tab_text("solo.md"))


def deletion_lands(root: Path) -> None:
    """An edit that empties the box deletes the passage (owner: "Can we
    support ability to delete content, including the whole section in a
    form, safely?"); emptying only the form's words deletes those."""
    print("merge, deletions:")
    ws, db, manuscript, ms, fake = _staged(root, "delete-ws")
    forms = _by_note(_call(ws, fake, "list"))
    alpha, gamma, add = forms["r-alpha"], forms["r-gamma"], forms["r-add"]
    r = _call(ws, fake, "decide", id=alpha["id"], verdict="edit",
              seen=alpha["current"], text="",
              prefix=alpha["prefix"], suffix=alpha["suffix"])
    check("an emptied box is held as a deletion of the whole passage",
          r["ruling"]["verdict"] == "delete" and r["ruling"]["keep"] == ""
          and r["ruling"]["context"] == {"head": "", "tail": " as it is."}, r)
    shown = _by_note(_call(ws, fake, "list"))["r-alpha"]
    check("the card shows the whole old passage struck",
          shown["widened"] and [g["op"] for g in shown["segments"]] == ["delete"]
          and shown["segments"][0]["text"] == "Alpha stays as it is.", shown)
    r = _call(ws, fake, "decide", id=gamma["id"], verdict="edit",
              seen=gamma["current"], text=gamma["prefix"] + gamma["suffix"],
              prefix=gamma["prefix"], suffix=gamma["suffix"])
    check("clearing only the form's words deletes those",
          r["ruling"]["verdict"] == "delete", r)
    r = _call(ws, fake, "decide", id=add["id"], verdict="edit",
              seen=add["current"], text="")
    check("emptying a form that adds a paragraph declines it",
          r["ruling"]["verdict"] == "decline", r)
    _rule_all(ws, fake, {"r-beta": ("accept", None)})
    r = _call(ws, fake, "merge", file="solo.md")
    text = (ms / "solo.md").read_text()
    check("merged, the deleted passages are gone with their blank lines, "
          "the rest landed, and the tab is pushed",
          r["stopped"] is None and r["pushed"] is True
          and text == "# Topic\n\nBeta, replaced.\n\nDelta closes the essay.\n",
          (r, text))
    check("the tab reads the same after the push",
          "Alpha" not in fake.tab_text("solo.md")
          and "Gamma" not in fake.tab_text("solo.md"), fake.tab_text("solo.md"))


def deleted_footnote_is_flagged(root: Path) -> None:
    print("merge, a deleted footnote still marked:")
    essay = ("# Topic\n\nA claim.[^R3]\n\n"
             "[^R3]: The note, about trajectories.\n")
    ws, db, manuscript, ms, fake = _staged(
        root, "footnote-ws", essay=essay,
        revisions=[{"old": "trajectories", "new": "threads", "note": "r-fn"}])
    fn = _by_note(_call(ws, fake, "list"))["r-fn"]
    r = _call(ws, fake, "decide", id=fn["id"], verdict="edit",
              seen=fn["current"], text="", prefix=fn["prefix"], suffix=fn["suffix"])
    assert r["ruling"]["verdict"] == "delete", r
    r = _call(ws, fake, "merge", file="solo.md")
    text = (ms / "solo.md").read_text()
    check("the footnote is deleted, and merge warns the marker still points to it",
          "[^R3]:" not in text and "A claim.[^R3]" in text
          and any("[^R3]" in w for w in r["warnings"]), (r, text))


def widened_edit_over_another_form(root: Path) -> None:
    print("decide, widened edit over another form:")
    essay = ("# Topic\n\nAlpha stays and Omega waits as it is.\n\n"
             "Beta is to be replaced.\n\nGamma is to be reworded.\n\n"
             "Delta closes the essay.\n")
    ws, db, manuscript, ms, fake = _staged(root, "overlap-ws", essay)
    forms = _by_note(_call(ws, fake, "list"))
    alpha = forms["r-alpha"]
    # A second open form in the same paragraph (a tab takes one producer's
    # batch at a time, so it is written straight into the record here).
    cols = [r["name"] for r in db.all("PRAGMA table_info(doc_threads)")]
    db.conn.execute(
        f"INSERT INTO doc_threads ({', '.join(cols)}) SELECT "
        + ", ".join("'dt-omega'" if c == "id" else "'Omega waits'"
                    if c == "proposed_old" else "origin_id || '-omega'"
                    if c == "origin_id" else c for c in cols)
        + " FROM doc_threads WHERE id = ?", (alpha["id"],))
    db.conn.commit()
    r = _call(ws, fake, "decide", id=alpha["id"], verdict="edit",
              seen=alpha["current"], text="Alpha moves and Omega sleeps here.",
              prefix=alpha["prefix"], suffix=alpha["suffix"])
    check("a widened edit over another open form's words is turned down",
          "error" in r and "another open form" in r["error"], r)


def widened_edit_after_accepting_a_neighbour(root: Path) -> None:
    print("merge, widened edit beside an accepted form:")
    essay = ("# Topic\n\nAlpha stays and Omega waits as it is.\n\n"
             "Delta closes the essay.\n")
    revs = [{"old": "Alpha stays", "new": "Alpha moves", "note": "r-alpha"},
            {"old": "Omega waits", "new": "Omega leaves", "note": "r-omega"}]
    ws, db, manuscript, ms, fake = _staged(root, "neighbour-ws", essay, revs)
    forms = _by_note(_call(ws, fake, "list"))
    r = _call(ws, fake, "decide", id=forms["r-omega"]["id"], verdict="accept",
              seen=forms["r-omega"]["current"])
    assert "error" not in r, r
    alpha = _by_note(_call(ws, fake, "list"))["r-alpha"]
    check("after the neighbour is accepted, the card reads it as landed",
          "Omega leaves" in alpha["suffix"] and "Omega waits" not in alpha["suffix"],
          alpha)
    r = _call(ws, fake, "decide", id=alpha["id"], verdict="edit",
              seen=alpha["current"], text="Alpha drifts and Omega leaves at last.",
              prefix=alpha["prefix"], suffix=alpha["suffix"])
    check("a widened edit beside an accepted neighbour is held", "error" not in r, r)
    r = _call(ws, fake, "merge", file="solo.md")
    text = (ms / "solo.md").read_text()
    check("it lands as the whole new passage, once, and pushes",
          r["stopped"] is None and r["pushed"] is True
          and "Alpha drifts and Omega leaves at last.\n" in text
          and text.count("Omega") == 1 and "as it is." not in text, (r, text))


def summary_counts_open_and_ruled(root: Path) -> None:
    print("summary:")
    ws, db, manuscript, ms, fake = _staged(root, "summary-ws")
    r = _call(ws, fake, "summary")
    check("summary counts every open form, none ruled",
          r["open"] == 4 and r["ruled"] == 0
          and r["tabs"] == {"solo.md": {"open": 4, "ruled": 0}}, r)
    _rule_all(ws, fake, {"r-beta": ("accept", None)})
    r = _call(ws, fake, "summary")
    check("a ruling shows in the summary at once", r["ruled"] == 1, r)
    _rule_all(ws, fake, {"r-alpha": ("decline", None), "r-gamma": ("accept", None),
                         "r-add": ("accept", None)})
    _call(ws, fake, "merge", file="solo.md")
    r = _call(ws, fake, "summary")
    check("after a merge the tab has no open forms",
          r["open"] == 0 and r["tabs"] == {}, r)


def merge_lands_the_rulings(root: Path) -> None:
    print("merge:")
    ws, db, manuscript, ms, fake = _staged(root, "merge-ws")
    fake.edit("tab-2", "{{Gamma, as proposed.}}", "{{Gamma, my words.}}")
    _rule_all(ws, fake, {"r-alpha": ("decline", None),
                         "r-beta": ("accept", None),
                         "r-gamma": ("accept", None),
                         "r-add": ("edit", "Epsilon, in the page's words.")})
    r = _call(ws, fake, "merge", file="solo.md")
    check("merge lands: 1 accepted, 2 modified, 1 declined, pushed",
          r["stopped"] is None and r["accepted"] == 1 and r["modified"] == 2
          and r["declined"] == 1 and r["pushed"] is True, r)
    text = (ms / "solo.md").read_text()
    check("the file has each ruling: the Doc's words, the page's words, "
          "the declined text kept",
          "Alpha stays as it is." in text and "Alpha moves" not in text
          and "Beta, replaced." in text and "Gamma, my words." in text
          and "Epsilon, in the page's words." in text
          and "Epsilon is added after Delta." not in text, text)
    check("no form markers in the file", "<<" not in text and "{{" not in text,
          text)
    tab = fake.tab_text("solo.md")
    check("the tab is cleared and reads as the file",
          "<<" not in tab and "{{" not in tab
          and "Epsilon, in the page's words." in tab
          and "Alpha stays as it is." in tab, tab)
    check("no form is left open", _open(db, manuscript) == 0)
    again = _call(ws, fake, "list")
    check("the list is empty after the merge", again["files"] == [], again)


def edit_splits_a_paragraph(root: Path) -> None:
    print("split:")
    ws, db, manuscript, ms, fake = _staged(root, "split-ws")
    _rule_all(ws, fake, {"r-alpha": ("decline", None),
                         "r-beta": ("edit", "Beta, first half.\nBeta, second half."),
                         "r-gamma": ("accept", None),
                         "r-add": ("accept", None)})
    held = _by_note(_call(ws, fake, "list"))["r-beta"]["ruling"]
    check("a typed line break is held as a paragraph break",
          held["text"] == "Beta, first half.\n\nBeta, second half.", held)
    r = _call(ws, fake, "merge", file="solo.md")
    text = (ms / "solo.md").read_text()
    check("the split lands as two paragraphs in the file and the tab",
          r["stopped"] is None
          and "Beta, first half.\n\nBeta, second half." in text
          and "Beta, first half." in fake.tab_text("solo.md").split("\n")
          and "Beta, second half." in fake.tab_text("solo.md").split("\n"),
          (r, text, fake.tab_text("solo.md")))


def merge_declines_everything(root: Path) -> None:
    print("decline:")
    ws, db, manuscript, ms, fake = _staged(root, "decline-ws")
    _rule_all(ws, fake, {n: ("decline", None)
                         for n in ("r-alpha", "r-beta", "r-gamma", "r-add")})
    r = _call(ws, fake, "merge", file="solo.md")
    check("every form declined", r["stopped"] is None and r["declined"] == 4
          and r["accepted"] == 0 and r["modified"] == 0, r)
    check("the file keeps its text", normalize_markdown(
        (ms / "solo.md").read_text()) == normalize_markdown(ESSAY))
    tab = fake.tab_text("solo.md")
    check("the tab drops every form and keeps the old text",
          "<<" not in tab and "{{" not in tab and "Beta is to be replaced."
          in tab and "Epsilon" not in tab, tab)


def merge_stops_on_a_doc_edit_after_ruling(root: Path) -> None:
    print("changed after ruling:")
    ws, db, manuscript, ms, fake = _staged(root, "changed-ws")
    _rule_all(ws, fake, {n: ("accept", None)
                         for n in ("r-alpha", "r-beta", "r-gamma", "r-add")})
    fake.edit("tab-2", "{{Beta, replaced.}}", "{{Beta, rewritten later.}}")
    r = _call(ws, fake, "merge", file="solo.md")
    check("a green half edited in the Doc after the ruling stops the merge",
          r["stopped"] == "changed" and "Beta, rewritten later." in r["message"],
          r)
    check("nothing landed", (ms / "solo.md").read_text() == ESSAY
          and _open(db, manuscript) == 4)
    listing = _call(ws, fake, "list")
    beta = _by_note(listing).get("beta") or next(
        f for f in listing["files"][0]["forms"] if "Beta" in (f["current"] or ""))
    check("the list sends that form back to To rule, flagged with the old ruling",
          beta["ruling"] is None and beta["ruling_stale"]
          and beta["ruling_stale"]["verdict"] == "accept"
          and listing["files"][0]["undecided"] == 1, beta)
    _call(ws, fake, "decide", id=beta["id"], verdict="accept", seen=beta["current"])
    again = _call(ws, fake, "list")["files"][0]
    check("a new ruling on the Doc's text clears the flag",
          again["undecided"] == 0 and all(not f["ruling_stale"] for f in again["forms"]), again)


# -------------------------------------------------------------- safety

def merge_stops_on_conflict(root: Path) -> None:
    print("conflict:")
    ws, db, manuscript, ms, fake = _staged(root, "conflict-ws")
    _rule_all(ws, fake, {n: ("accept", None)
                         for n in ("r-alpha", "r-beta", "r-gamma", "r-add")})
    local = ESSAY.replace("Delta closes the essay.",
                          "Delta closes the essay, edited locally.")
    (ms / "solo.md").write_text(local)
    fake.edit("tab-2", "# Topic", "# Topic, retitled in the Doc")
    tab_before = fake.tab_text("solo.md")
    listing = _call(ws, fake, "list")
    group = listing["files"][0]
    check("the list marks the file in conflict and shows both sides",
          group["state"] == "conflict"
          and "retitled in the Doc" in group["diff"]["doc"]
          and "edited locally" in group["diff"]["local"], group.get("diff"))
    r = _call(ws, fake, "merge", file="solo.md")
    check("merge stops on a conflict and shows both sides of doc diff",
          r["stopped"] == "conflict"
          and "retitled in the Doc" in r["diff"]["doc"]
          and "edited locally" in r["diff"]["local"], r)
    check("no pull: the local edit stays",
          (ms / "solo.md").read_text() == local)
    check("no push: the tab is as it was, forms and all",
          fake.tab_text("solo.md") == tab_before)
    check("the forms stay open", _open(db, manuscript) == 4)


def merge_never_pulls_a_stale_tab(root: Path) -> None:
    print("stale tab:")
    ws, db, manuscript, ms, fake = _staged(root, "stale-ws")
    _rule_all(ws, fake, {n: ("accept", None)
                         for n in ("r-alpha", "r-beta", "r-gamma", "r-add")})
    # Another session landed an edit locally and recorded the file as the
    # tab's base without the tab taking it: the tab now holds an OLDER
    # text of the file, and reads as if only the Doc had moved.
    newer = ESSAY.replace("Delta closes the essay.",
                          "Delta closes the essay, as accepted elsewhere.")
    (ms / "solo.md").write_text(newer)
    with contextlib.redirect_stdout(io.StringIO()):
        api.collect(db, manuscript, {})
    meta = gdocs._mapping(db, manuscript)
    meta["gdocs"]["solo.md"]["pushed_hash"] = _h(normalize_markdown(newer))
    gdocs._save_mapping(db, manuscript, meta)
    tab_before = fake.tab_text("solo.md")
    r = _call(ws, fake, "merge", file="solo.md")
    check("a tab holding an older version of the file is not pulled",
          r["stopped"] == "stale" and "older text" in r["message"], r)
    check("the file keeps the newer edit",
          (ms / "solo.md").read_text() == newer)
    check("the tab and the threads are as they were",
          fake.tab_text("solo.md") == tab_before
          and _open(db, manuscript) == 4)


def merge_keeps_illustration_lines(root: Path) -> None:
    print("illustrations:")
    tagged = ("[Illustration: A gem ⇢ a-gem.md]\n"
              "![](_illustrations/a-gem-0000-01.png)")
    ws, db, manuscript, ms, fake = _staged(
        root, "illus-ws", ESSAY + "\n" + tagged + "\n")
    _rule_all(ws, fake, {n: ("accept", None)
                         for n in ("r-alpha", "r-beta", "r-gamma", "r-add")})
    r = _call(ws, fake, "merge", file="solo.md")
    after = (ms / "solo.md").read_text()
    check("the merge lands", r["stopped"] is None and r["accepted"] == 4, r)
    check("the illustration line is still under its tag", tagged in after,
          after)
    check("the embed line never reaches the tab",
          "_illustrations" not in fake.tab_text("solo.md"))

    # The guard behind the landing: a line the landing dropped is put back
    # (under its tag, else after the line it followed); one with no place
    # is named.
    before = "# T\n\nAlpha.\n![](_illustrations/x-01.png)\n\nBeta.\n"
    text, back, missing = forms_page.keep_embeds(
        before, "# T\n\nAlpha, edited.\n\nBeta.\n", ms)
    check("a dropped line whose neighbour is gone is named, not guessed",
          back == [] and missing == ["![](_illustrations/x-01.png)"],
          (text, back, missing))
    text, back, missing = forms_page.keep_embeds(
        before, "# T\n\nAlpha.\n\nBeta, edited.\n", ms)
    check("a dropped line goes back after the line it followed",
          "Alpha.\n![](_illustrations/x-01.png)\n" in text
          and back == ["![](_illustrations/x-01.png)"] and missing == [],
          text)


def unknown_method(root: Path) -> None:
    print("transport:")
    ws, db, manuscript, ms, fake = _staged(root, "transport-ws")
    r = _call(ws, fake, "frobnicate")
    check("an unknown method is an error, not an exception",
          r == {"error": "unknown method 'frobnicate'"}, r)
    r = _call(ws, fake, "decide", id="dt-nope", verdict="accept", seen="x")
    check("an unknown form is an error", "error" in r, r)


def queue_runs_one_merge_at_a_time(_root: Path) -> None:
    print("queue:")
    import threading
    import time
    key = ("test-ws", "queue-book")
    gate = threading.Event()
    seen: list[str] = []
    live = {"now": 0, "most": 0}

    def run_one(file: str) -> dict:
        live["now"] += 1
        live["most"] = max(live["most"], live["now"])
        gate.wait(5)
        seen.append(file)
        live["now"] -= 1
        if file == "bad.md":
            raise RuntimeError("the Doc could not be read")
        return {"file": file, "stopped": None, "message": "landed",
                "accepted": 1, "modified": 0, "declined": 0,
                "warnings": [], "pushed": True, "url": None}

    forms_page.enqueue(key, "a.md", run_one)
    forms_page.enqueue(key, "b.md", run_one)
    forms_page.enqueue(key, "b.md", run_one)
    q = forms_page.enqueue(key, "bad.md", run_one)
    check("a tab pressed twice is queued once; the first is running",
          q["running"] == "a.md" and q["pending"] == ["b.md", "bad.md"]
          or q["pending"] == ["a.md", "b.md", "bad.md"], q)
    gate.set()
    for _ in range(100):
        q = forms_page.queue_status(key)
        if not q["running"] and not q["pending"] and len(q["results"]) == 3:
            break
        time.sleep(0.05)
    check("the merges ran in the order pressed, never two at once",
          seen == ["a.md", "b.md", "bad.md"] and live["most"] == 1,
          (seen, live))
    check("each tab's result is kept for the page",
          q["results"]["a.md"]["pushed"] and q["results"]["b.md"]["pushed"], q)
    check("a merge that raises is reported, and the queue goes on",
          q["results"]["bad.md"]["stopped"] == "error"
          and "could not be read" in q["results"]["bad.md"]["message"], q)
    forms_page.enqueue(key, "a.md", run_one)
    for _ in range(100):
        if forms_page.queue_status(key)["results"].get("a.md"):
            break
        time.sleep(0.05)
    check("an idle queue starts again when a tab is pressed",
          seen[-1] == "a.md" and len(seen) == 4, seen)

    # An LGTM on a comment (para_comments.py) asks to hear how its merge
    # ended. A merge of the file already running may have read its rulings
    # before this one was made, so the file is merged once more.
    gate.clear()
    ended: list[tuple[int, str]] = []
    forms_page.enqueue(key, "a.md", run_one)
    for _ in range(100):
        if forms_page.queue_status(key)["running"] == "a.md":
            break
        time.sleep(0.05)
    q = forms_page.enqueue(key, "a.md", run_one,
                           after=lambda r: ended.append((len(seen), r["message"])))
    check("a ruling made while its file is merging queues the file again",
          q["running"] == "a.md" and q["pending"] == ["a.md"], q)
    gate.set()
    for _ in range(100):
        if ended:
            break
        time.sleep(0.05)
    check("and hears of the merge that began after it, not the one under way",
          ended == [(6, "landed")] and len(seen) == 6, (ended, seen))

    # The same, while the file waits to land a settled conflict: the merge
    # follows that landing, and is what the LGTM hears of.
    def landing(ok: bool):
        def call(file: str) -> dict:
            seen.append("conflict")
            return {"file": file, "stopped": None if ok else "conflict",
                    "message": "conflict landed" if ok else "still differs"}
        call.conflict = True
        return call

    for ok, told, ran in ((True, "landed", ["conflict", "c.md"]),
                          (False, "still differs", ["conflict"])):
        ended.clear()
        del seen[:]
        forms_page.enqueue(key, "c.md", landing(ok), start=False)
        forms_page.enqueue(key, "c.md", run_one,
                           after=lambda r: ended.append((len(seen), r["message"])))
        for _ in range(100):
            if ended:
                break
            time.sleep(0.05)
        check("a waiting conflict lands first, then the merge" if ok else
              "a conflict that does not land stops there, with its reason",
              seen == ran and ended == [(len(ran), told)], (seen, ended))


# ---------------------------------------------------------- filter forms
# Forms a filter pass wrote into a tab (`filter push`) are ruled and
# merged on the page like an outside caller's (it-1eeeae6c6d52). Merge
# lands them through `filter resolve`'s own code, then pushes.

def _filter_staged(root: Path, name: str):
    """A doc-road filter run on solo.md: three paragraphs' rewrites out
    in the tab as forms, pushed from a known base."""
    db, manuscript, ms, fake = _doc_run(
        root, name, {2: "Alpha, said once.", 4: "Gamma, said plainly.",
                     6: "Omega closes it."})
    with contextlib.redirect_stdout(io.StringIO()):
        out = api.filter_push(db, manuscript, {}, "solo.md",
                              services=lambda: (fake, fake))
    assert out["written"] == 3, out
    meta = gdocs._mapping(db, manuscript)
    meta["gdocs"]["solo.md"].update(
        checked_out=True,
        pushed_hash=_h(normalize_markdown(DOC_ESSAY)))
    gdocs._save_mapping(db, manuscript, meta)
    ws = root / name
    audiobook._SESSIONS.pop((str(ws), "book"), None)
    audiobook.session(str(ws), "book", inline=True)
    return ws, db, manuscript, ms, fake


def filter_forms_are_cards_and_merge(root: Path) -> None:
    print("filter forms:")
    ws, db, manuscript, ms, fake = _filter_staged(root, "filter-ws")
    listing = _call(ws, fake, "list")
    group = next(g for g in listing["files"] if g["file"] == "solo.md")
    forms = {f["proposed"]: f for f in group["forms"]}
    check("the filter's forms are cards, not a count under others",
          len(forms) == 3 and group["others"] == {}
          and all(f["producer"] == "filter" and f["found"]
                  for f in forms.values())
          and group["origins"] == ["duplicate-words"], group)
    fake.edit("tab-2", "{{Gamma, said plainly.}}", "{{Gamma, my words.}}")
    forms = {f["proposed"]: f for g in _call(ws, fake, "list")["files"]
             for f in g["forms"]}
    for proposed, verdict, text in (
            ("Alpha, said once.", "decline", None),
            ("Gamma, said plainly.", "accept", None),
            ("Omega closes it.", "edit", "Omega ends it.")):
        r = _call(ws, fake, "decide", id=forms[proposed]["id"],
                  verdict=verdict, seen=forms[proposed]["current"], text=text)
        check(f"a {verdict} ruling is held on a filter form",
              "error" not in r, r)
    r = _call(ws, fake, "merge", file="solo.md")
    check("merge lands the filter's forms and pushes",
          r["stopped"] is None and r["pushed"] is True
          and r["accepted"] == 0 and r["modified"] == 2
          and r["declined"] == 1, r)
    text = (ms / "solo.md").read_text()
    check("the file has each ruling: the Doc's words, the page's words, "
          "the declined paragraph kept",
          "Alpha opens the essay" in text and "Alpha, said once." not in text
          and "Gamma, my words." in text and "Omega ends it." in text
          and "<<" not in text and "{{" not in text, text)
    tab = fake.tab_text("solo.md")
    check("the tab is cleared and reads as the file",
          "<<" not in tab and "{{" not in tab and "Omega ends it." in tab,
          tab)
    run = db.one("SELECT status FROM filter_runs WHERE manuscript_id = ?",
                 (manuscript["id"],))
    check("the filter run is settled, as `filter resolve` leaves it",
          run["status"] == "settled" and _open(db, manuscript) == 0, run)
    # 2026-11-13 (recapitulation.md, claim-status): the reworded cards
    # read as "accepted" and the run as "active" right after Merge. The
    # record says otherwise: a rewording, in the Doc or on the page, is
    # revised evidence and its thread keeps the staged text.
    ev = sorted(r["signal"] for r in db.all(
        "SELECT signal FROM evidence WHERE manuscript_id = ? AND "
        "evidence_type = 'filter_edit' AND signal != 'accepted'",
        (manuscript["id"],)))
    # ('accepted' rows are the triage verdicts, before the forms went out.)
    check("each rewording is revised evidence, the decline declined",
          ev == ["declined", "revised", "revised"], ev)
    revised = db.all(
        "SELECT proposed_new, metadata FROM doc_threads WHERE "
        "manuscript_id = ? AND origin_type = 'filter' AND state = 'cleaned'",
        (manuscript["id"],))
    check("a revised thread holds the author's words and the staged ones",
          sorted(r["proposed_new"] for r in revised)
          == ["Gamma, my words.", "Omega ends it."]
          and all(json.loads(r["metadata"]).get("original_new")
                  for r in revised), [dict(r) for r in revised])
    check("the merge pushed: the tab's text is the file's",
          gdocs.unchanged_since_push(db, manuscript, "solo.md")
          and " ".join(tab.split()) == " ".join(text.split()), (tab, text))


# ------------------------------------------------------------ lens forms
# Forms a lens wrote into a tab (`lens push`) are cards too, labelled
# with the lens, and Merge lands them through `lens resolve`'s own code.
# A file whose only open forms are a lens's is listed.

def lens_forms_are_cards_and_merge(root: Path) -> None:
    print("lens forms:")
    db, manuscript, ms, fake = _lens_forms_out(root, "lens-ws",
                                               _SurgicalDocFake)
    meta = gdocs._mapping(db, manuscript)
    meta["gdocs"]["solo.md"].update(
        checked_out=True, pushed_hash=_h(normalize_markdown(DOC_ESSAY)))
    gdocs._save_mapping(db, manuscript, meta)
    ws = root / "lens-ws"
    audiobook._SESSIONS.pop((str(ws), "book"), None)
    audiobook.session(str(ws), "book", inline=True)
    listing = _call(ws, fake, "list")
    group = next((g for g in listing["files"] if g["file"] == "solo.md"),
                 None)
    check("a file whose only open forms are a lens's is listed",
          group is not None, listing)
    forms = {f["old"]: f for f in group["forms"]}
    check("the lens's forms are cards labelled with the lens, not a "
          "count under others",
          len(forms) == 2 and group["others"] == {}
          and all(f["producer"] == "lens" and f["found"]
                  for f in forms.values())
          and group["origins"] == ["tidy-lens"], group)
    r = _call(ws, fake, "decide", id=forms[_ALPHA_OLD]["id"],
              verdict="edit", seen=forms[_ALPHA_OLD]["current"],
              text="Alpha opens the essay, once.")
    check("an edit ruling is held on a lens form", "error" not in r, r)
    r = _call(ws, fake, "decide", id=forms[_GAMMA_OLD]["id"],
              verdict="decline", seen=forms[_GAMMA_OLD]["current"])
    check("a decline ruling is held on a lens form", "error" not in r, r)
    r = _call(ws, fake, "merge", file="solo.md")
    check("merge lands the lens forms and pushes",
          r["stopped"] is None and r["pushed"] is True
          and r["modified"] == 1 and r["declined"] == 1, r)
    text = (ms / "solo.md").read_text()
    check("the file has the page's words and the declined paragraph kept",
          "Alpha opens the essay, once." in text and _GAMMA_OLD in text
          and _GAMMA_NEW not in text and "<<" not in text, text)
    tab = fake.tab_text("solo.md")
    check("the tab is cleared and reads as the file",
          "<<" not in tab and "{{" not in tab
          and "Alpha opens the essay, once." in tab, (tab, r))
    ev = sorted(r["signal"] for r in db.all(
        "SELECT signal FROM evidence WHERE manuscript_id = ? AND "
        "evidence_type = 'lens_edit'", (manuscript["id"],)))
    check("the page's edit is revised lens evidence, the decline declined",
          ev == ["declined", "revised"], ev)
    check("no lens form is left open", _open(db, manuscript) == 0)


def lens_resolve_reads_an_emptied_half_as_decline(root: Path) -> None:
    print("lens resolve, emptied green half:")
    db, manuscript, ms, fake = _lens_forms_out(root, "lens-empty-ws",
                                               _SurgicalDocFake)
    fake.edit("tab-2", "{{" + _GAMMA_NEW + "}}", "{{}}")
    with contextlib.redirect_stdout(io.StringIO()):
        done = api.lens_resolve(db, manuscript, {}, "solo.md",
                                services=lambda: (fake, fake))
    text = (ms / "solo.md").read_text()
    check("an emptied green half is a decline, the old text kept",
          done["declined"] == 1 and done["accepted"] == 1
          and _GAMMA_OLD in text, (done, text))


def word_diff_segments(_root: Path) -> None:
    print("word diff:")
    from authorlm.forms_page import word_diff
    old = "The mind returns to what it loves, again and again."
    check("a prepended sentence is the only insert; the rest stays plain",
          word_diff(old, "First comes the claim. " + old) == [
              {"op": "insert", "text": "First comes the claim. "},
              {"op": "equal", "text": old}],
          word_diff(old, "First comes the claim. " + old))
    got = word_diff("one two three four five", "one TWO three FOUR five")
    check("separate word changes stay apart, kept words between them plain",
          got == [{"op": "equal", "text": "one "},
                  {"op": "delete", "text": "two"}, {"op": "insert", "text": "TWO"},
                  {"op": "equal", "text": " three "},
                  {"op": "delete", "text": "four"}, {"op": "insert", "text": "FOUR"},
                  {"op": "equal", "text": " five"}], got)
    got = word_diff("red cat and big dog", "blue cat or small dog")
    check("a space or one short word between two changes folds into them",
          got == [{"op": "delete", "text": "red cat and big"},
                  {"op": "insert", "text": "blue cat or small"},
                  {"op": "equal", "text": " dog"}], got)
    got2 = word_diff("red kitten and dog", "blue kitten or dog")
    check("a longer kept word between two changes stays plain",
          {"op": "equal", "text": " kitten "} in got2, got2)
    check("segments rebuild both sides",
          "".join(g["text"] for g in got if g["op"] != "insert")
          == "red cat and big dog"
          and "".join(g["text"] for g in got if g["op"] != "delete")
          == "blue cat or small dog")
    check("*emphasis* marks stay in the text",
          word_diff("a *bold* claim here", "a *bolder* claim here")[1]
          == {"op": "delete", "text": "bold"})


# ------------------------------------------------------------ accept all

def accept_all_rules_every_open_form(root: Path) -> None:
    """Accept all on a file's card: every form To rule takes an accept
    ruling through `decide`, as a single Accept does; nothing merges."""
    print("accept all:")
    ws, db, manuscript, ms, fake = _staged(root, "accept-all-ws")
    forms = _by_note(_call(ws, fake, "list"))
    _call(ws, fake, "decide", id=forms["r-beta"]["id"], verdict="decline",
          seen=forms["r-beta"]["current"])
    todo = [f for n, f in forms.items() if n != "r-beta"]
    r = _call(ws, fake, "accept_all", file="solo.md",
              forms=[{"id": f["id"], "seen": f["current"]} for f in todo]
              + [{"id": "no-such-form", "seen": "x"}])
    check("each form still to rule is accepted, as the page showed it",
          r["accepted"] == 3 and all(
              r["rulings"][f["id"]]["verdict"] == "accept"
              and r["rulings"][f["id"]]["seen"] == f["current"]
              for f in todo), r)
    check("a form not open in this file is named, the rest still ruled",
          list(r["errors"]) == ["no-such-form"], r["errors"])
    after = _by_note(_call(ws, fake, "list"))
    check("the list shows them Decided; the earlier decline stands",
          all(after[n]["ruling"]["verdict"] == "accept"
              for n in ("r-alpha", "r-gamma", "r-add"))
          and after["r-beta"]["ruling"]["verdict"] == "decline", after)
    check("nothing merged: the file and the open forms are as they were",
          (ms / "solo.md").read_text() == ESSAY and _open(db, manuscript) == 4)
    src = (Path(__file__).resolve().parents[1] / "web" / "audiobook" / "src"
           / "MergeForms.tsx").read_text(encoding="utf-8")
    check("the page asks before accepting all and uses accept_all",
          "window.confirm(`Accept all ${open.length} form" in src
          and '"accept_all"' in src and "Open tab ↗" in src)


# -------------------------------------------------------- cached listing

def cached_listing_answers_at_once(root: Path) -> None:
    """The page's list is the server's cached copy, with rulings laid
    over it; the Doc is read again in the background."""
    print("cached listing:")
    ws, db, manuscript, ms, fake = _staged(root, "cache-ws")
    key = (str(ws), "book")
    forms_page._CACHE.pop(key, None)
    reads = []

    def read(tdb):
        reads.append(1)
        with _google(fake), contextlib.redirect_stdout(io.StringIO()):
            return forms_page.listing(tdb, manuscript, fake, fake)

    first = forms_page.cached_listing(key, db, manuscript, read, watch=False)
    check("with no copy yet, the first list reads the Doc",
          len(reads) == 1 and first["total"] == 4
          and first["refreshing"] is False and first["cached_at"], first)
    fake.edit("tab-2", "{{Gamma, as proposed.}}", "{{Gamma, my words.}}")
    again = forms_page.cached_listing(key, db, manuscript, read,
                                      refresh=True, watch=False)
    check("the next list answers from the copy, with its age, no read",
          len(reads) == 1 and isinstance(again["age"], float)
          and _by_note(again)["r-gamma"]["current"] == "Gamma, as proposed.",
          again)
    check("asking for a refresh says a read is under way",
          again["refreshing"] is True)
    alpha = _by_note(again)["r-alpha"]
    forms_page.decide(db, manuscript, alpha["id"], "accept", alpha["current"])
    ruled = forms_page.cached_listing(key, db, manuscript, read, watch=False)
    check("a ruling made since the read shows at once on the copy",
          _by_note(ruled)["r-alpha"]["ruling"]["verdict"] == "accept"
          and ruled["files"][0]["undecided"] == 3 and len(reads) == 1, ruled)
    fp = forms_page._fingerprint(db, manuscript)
    beta = _by_note(ruled)["r-beta"]
    db.update("doc_threads", beta["id"], {"state": "resolved"})
    check("a form settled elsewhere changes the database's fingerprint",
          forms_page._fingerprint(db, manuscript) != fp)
    gone = forms_page.cached_listing(key, db, manuscript, read, watch=False)
    check("and drops off the copy before the next read",
          "r-beta" not in _by_note(gone) and gone["total"] == 3, gone)
    forms_page.refresh_cache(key, db, manuscript, read)
    fresh = forms_page.cached_listing(key, db, manuscript, read, watch=False)
    check("a read brings in the Doc's edit",
          len(reads) == 2
          and _by_note(fresh)["r-gamma"]["current"] == "Gamma, my words.",
          fresh)

    def broken(_tdb):
        raise RuntimeError("quota")
    forms_page.refresh_cache(key, db, manuscript, broken)
    kept = forms_page.cached_listing(key, db, manuscript, read, watch=False)
    check("a failed read keeps the last copy and says why",
          kept["total"] == 3 and "quota" in kept["refresh_error"], kept)
    src = (Path(__file__).resolve().parents[1] / "web" / "audiobook" / "src"
           / "MergeForms.tsx").read_text(encoding="utf-8")
    check("the page asks for the cached copy and reads about once a minute",
          "cached: true" in src and "REFRESH_MS = 60000" in src)
    forms_page._CACHE.pop(key, None)


def background_reader_follows_kicks_and_the_database(root: Path) -> None:
    print("background reader:")
    ws, db, manuscript, ms, fake = _staged(root, "watch-ws")
    key = (str(ws), "watch")
    forms_page._CACHE.pop(key, None)
    reads = []

    def read(_tdb):
        reads.append(1)
        return {"doc_url": None, "files": [], "total": 0, "conflicts": 0}

    import time
    saved = forms_page.WATCH_EVERY, forms_page.REFRESH_EVERY
    forms_page.WATCH_EVERY, forms_page.REFRESH_EVERY = 0.05, 3600.0

    def settle_until(n):
        end = time.monotonic() + 5
        while len(reads) < n and time.monotonic() < end:
            time.sleep(0.02)
        time.sleep(0.15)
    try:
        forms_page.start_watch(key, manuscript, read,
                               lambda: api.open_db(str(ws)))
        settle_until(1)
        check("it reads once when started", len(reads) == 1, reads)
        time.sleep(0.2)
        check("then waits: nothing changed, the minute is not up",
              len(reads) == 1, reads)
        forms_page.kick(key)
        settle_until(2)
        check("a kick (a merge, the page) reads at once", len(reads) == 2)
        tid = db.one("SELECT id FROM doc_threads WHERE state = 'written'")["id"]
        db.update("doc_threads", tid, {"state": "resolved"})
        settle_until(3)
        check("forms pushed or settled by another process read within "
              "seconds", len(reads) == 3, reads)
        forms_page.REFRESH_EVERY = 0.1
        settle_until(5)
        check("and it reads again once the interval is up", len(reads) >= 4)
    finally:
        forms_page.WATCH_EVERY, forms_page.REFRESH_EVERY = saved


def main() -> None:
    root = Path(tempfile.mkdtemp(prefix="forms-page-"))
    for fn in (word_diff_segments, rulings_on_marked_text, list_shows_the_doc_as_it_stands,
               list_sorts_gone_forms_as_invalid, list_is_in_reading_order,
               decide_holds_rulings,
               merge_lands_the_rulings, edit_splits_a_paragraph, widened_edit_lands,
               widened_edit_over_another_form, deletion_lands,
               deleted_footnote_is_flagged,
               widened_edit_after_accepting_a_neighbour,
               summary_counts_open_and_ruled, merge_declines_everything,
               merge_stops_on_a_doc_edit_after_ruling,
               merge_stops_on_conflict, merge_never_pulls_a_stale_tab,
               merge_keeps_illustration_lines, unknown_method,
               queue_runs_one_merge_at_a_time,
               filter_forms_are_cards_and_merge,
               lens_forms_are_cards_and_merge,
               lens_resolve_reads_an_emptied_half_as_decline,
               accept_all_rules_every_open_form,
               cached_listing_answers_at_once,
               background_reader_follows_kicks_and_the_database):
        fn(root)
    print(f"OK — {PASSED} Merge forms checks")


if __name__ == "__main__":
    main()
