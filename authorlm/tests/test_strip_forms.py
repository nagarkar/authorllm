"""Merge forms on a comic strip's lines: the units filters, lenses and
`revise stage` see on a strip are the words of its live lines, each form
sits on its own line, a landing that would change a line's speaker or a
panel's lines is stopped, and the strip editor's three methods
(`stripForms`, `ruleForm`, `mergeStrip` on `/api/comic`) read, rule and
merge the same forms the Merge forms page does.

Source: the owner's ask of 2026-12-27 (merge forms for strip dialogue,
reviewed on the Merge forms page and on each balloon in the strip editor).

The strip is made up. Hermetic: Google is the `_SurgicalDocFake` from
test_passes.py (which pins config, .env and the model client away from the
real ones on import); no network, no model.
Run: python3 tests/test_strip_forms.py
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import sys
from pathlib import Path
import tempfile

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

from test_passes import _SurgicalDocFake  # noqa: E402

from authorlm import (api, audiobook, comic, comic_page, findings,  # noqa: E402
                      form_grammar, forms_page, gdocs, lenses, passes,
                      staging)
from authorlm.cli import main as cli_main  # noqa: E402
from authorlm.normalize import normalize_markdown  # noqa: E402
from authorlm.revisions import strip_embed_lines  # noqa: E402

PASSED = 0


def check(label: str, condition: bool, context: object = "") -> None:
    global PASSED
    assert condition, f"FAIL: {label}\n{context}"
    PASSED += 1
    print(f"  ok: {label}")


STEM = "001-kettle"
REL = f"{STEM}.md"

# Made up. The Take repeats a strip line inside an Omit block, and the
# hidden middle panel says "No.", which the last panel's line also opens
# with: both are places a form must not land.
STRIP = """# **#1 · The Kettle**

[Omit: all]
## Exchange
topic: tea at dawn
[/Omit]

[Omit: all]
## Take 1
casting: A = ann; B = bob
Panel: a kitchen | cast: ann, bob
ANN: The kettle is cold.
BOB: Then warm it.
[/Omit]

[Strip: The Kettle | number: 1]
[Illustration: A kitchen at dawn. ⇢ kitchen-dawn.md | cast: ann, bob]
![](_illustrations/kitchen-dawn-01.png)
ANN: The kettle is cold.
BOB: Then warm it.

[Illustration: The stove is lit. ⇢ stove-lit.md | cast: bob]
![](_illustrations/stove-lit-01.png)
BOB (shout): No.
sfx: HISS

[Illustration: Two cups on the table. ⇢ two-cups.md | cast: ann]
![](_illustrations/two-cups-01.png)
ANN: No. Not yet.
caption: Later.
[/Strip]
"""

LAYOUT = {"panels": {
    "kitchen-dawn": {"balloons": {"0": {"x": 0.1, "y": 0.1}, "1": {"x": 0.6, "y": 0.2}}},
    "two-cups": {"balloons": {"0": {"x": 0.2, "y": 0.1}}, "sfx": {}}},
    "hidden": ["stove-lit"]}


def _in_strip(old: str, new: str) -> str:
    """STRIP with `old` replaced in the strip block only (the Take repeats
    some lines)."""
    head, mark, body = STRIP.partition("[Strip:")
    return head + mark + body.replace(old, new)


def _lines(text: str) -> list[str]:
    """The file's non-blank rows: the fake Doc's export puts a blank line
    between a panel's lines, which the strip parser reads the same."""
    return [r for r in text.split("\n") if r.strip()]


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
    def boom(*_a, **_k):
        raise AssertionError("a Google service was asked for")
    saved = (gdocs.get_service, gdocs.get_docs_service)
    gdocs.get_service = gdocs.get_docs_service = boom
    try:
        yield
    finally:
        gdocs.get_service, gdocs.get_docs_service = saved


def _series(root: Path, name: str, doc: bool = True):
    """A comic series `book` holding the strip, its layout and its art,
    collected; with `doc`, the strip's tab pushed level in a fake Doc."""
    ws = root / name
    ms = ws / "book"
    (ms / "_illustrations").mkdir(parents=True)
    (ms / REL).write_text(STRIP)
    (ms / comic.SERIES_FILE).write_text('[series]\ntitle = "Kettle"\n')
    for key in ("kitchen-dawn", "stove-lit", "two-cups"):
        (ms / "_illustrations" / f"{key}-01.png").write_bytes(b"png")
    comic.layout_path(ms, STEM).write_text(json.dumps(LAYOUT))
    with contextlib.redirect_stdout(io.StringIO()):
        cli_main(["--workspace", str(ws), "init", "--name", "book",
                  "--path", str(ms), "--extraction", "off"])
    db = api.open_db(str(ws))
    manuscript = api.get_manuscript(db)
    with contextlib.redirect_stdout(io.StringIO()):
        api.collect(db, manuscript, {})
    fake = None
    if doc:
        tab = strip_embed_lines(STRIP)
        fake = _SurgicalDocFake([("book", ""), (REL, tab)], render=True)
        meta = gdocs._mapping(db, manuscript)
        links = meta.setdefault("gdocs", {})
        links["_master_id"] = "doc-fake"
        links["_container_tab"] = "tab-1"
        links[REL] = {"tab_id": "tab-2", "checked_out": False,
                      "pushed_hash": _h(normalize_markdown(tab))}
        gdocs._save_mapping(db, manuscript, meta)
    audiobook._SESSIONS.pop((str(ws), "book"), None)
    audiobook.session(str(ws), "book", inline=True)
    return ws, db, manuscript, ms, fake


def _comic(ws: Path, fake, method: str, **params):
    ctx = _google(fake) if fake is not None else _no_google()
    with ctx, contextlib.redirect_stdout(io.StringIO()):
        return comic_page.dispatch(method, {"manuscript": "book", "stem": STEM,
                                            **params}, workspace=str(ws))


def _tab(fake) -> str:
    """The tab's text with each line break inside a paragraph (U+000B,
    how a strip's lines sit in the Doc) shown as a newline."""
    return next(t["body"] for t in fake.tabs
                if t["id"] == "tab-2").replace("\x0b", "\n")


REVISIONS = [
    {"old": "The kettle is cold.", "new": "The kettle is ice.", "note": "r-kettle"},
    {"old": "No.", "new": "Not now.", "note": "r-no"},
    {"old": "Later.", "new": "Much later.", "note": "r-later"},
]


def _stage(db, manuscript, fake, revisions=None):
    with _google(fake), contextlib.redirect_stdout(io.StringIO()):
        return api.stage_revisions(db, manuscript, REL, revisions or REVISIONS,
                                   "harvest", fake, fake)


# ------------------------------------------------------------------ tests

def test_units_are_live_line_words() -> None:
    print("units on a strip: the words of its live lines, nothing else")
    hidden = {"stove-lit"}
    units = passes.paragraphs_of(STRIP, hidden)
    check("only the shown panels' lines, in order, without prefixes",
          units == ["The kettle is cold.", "Then warm it.", "No. Not yet.", "Later."],
          units)
    check("with nothing hidden every panel's lines count",
          len(passes.paragraphs_of(STRIP)) == 6)
    check("a file with no [Strip] block keeps its paragraphs",
          passes.paragraphs_of("# T\n\nOne.\n\nTwo.\n") == ["# T", "One.", "Two."])
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        (root / "_illustrations").mkdir()
        comic.layout_path(root, STEM).write_text(json.dumps(LAYOUT))
        check("file_units reads the hidden panels from the layout file",
              passes.file_units(root, REL, STRIP) == units)
        text = lenses.strip_text({"path": str(root)}, REL, STRIP)
        check("a lens reads the strip's live lines, not its Omit sections",
              "Take 1" not in text and "ANN: No. Not yet." in text
              and "BOB (shout)" not in text, text)
        entry, why = findings.edit_entry(units, "ANN: The kettle", "ANN: A kettle",
                                         "n", set())
        check("a lens quote reaching into a speaker prefix anchors to nothing",
              entry is None, why)


def test_staging_door_on_a_strip() -> None:
    print("the staging door on a strip: one line's words, its identity kept")
    with tempfile.TemporaryDirectory() as d:
        ws, db, manuscript, ms, _ = _series(Path(d), "door", doc=False)
        rows = staging.stage_edits(db, manuscript["id"], "run1", REL, STRIP,
                                   [{"n": 3, "new": "No. Not yet, Bob.", "why": "w"}])
        meta = json.loads(rows[0]["metadata"])
        check("unit 3 is the last panel's first line (the hidden panel skipped)",
              rows[0]["proposed_old"] == "No. Not yet."
              and meta["strip"]["panel"] == "two-cups" and meta["strip"]["n"] == 0
              and meta["strip"]["speaker"] == "ANN", meta)
        marked = passes.compose_marked_text(STRIP, rows)
        check("the form goes on that line, around its words, and nothing else moves",
              "ANN: <<No. Not yet.>>{{No. Not yet, Bob.}}" in marked
              and "BOB (shout): No.\n" in marked
              and form_grammar.strip_replacements(marked)[0] == STRIP, marked)
        landed = staging.apply_accepted(STRIP, rows)
        check("applied, only those words change",
              landed == STRIP.replace("ANN: No. Not yet.", "ANN: No. Not yet, Bob."))
        try:
            staging.stage_edits(db, manuscript["id"], "run2", REL, STRIP,
                                [{"n": 1, "new": "Cold.\nBOB: Warm it.", "why": "w"}])
            raised = ""
        except ValueError as err:
            raised = str(err)
        check("new words spanning lines are not staged", "one line" in raised, raised)
        changed = _in_strip("ANN: No. Not yet.", "ANN: Not yet.")
        try:
            passes.compose_marked_text(changed, rows)
            raised = ""
        except ValueError as err:
            raised = str(err)
        check("a line that changed since staging is drift, not a guess",
              "no longer matches" in raised, raised)


def test_review_findings() -> None:
    print("the edges: all panels hidden, tags in words, a renumbered line, "
          "embeds and emphasis in placement")
    with tempfile.TemporaryDirectory() as d:
        ws, db, manuscript, ms, _ = _series(Path(d), "edges", doc=False)
        layout = comic.layout_path(ms, STEM)
        layout.write_text(json.dumps({"panels": {}, "hidden": [
            "kitchen-dawn", "stove-lit", "two-cups"]}))
        check("a strip with every panel hidden has no units at the door",
              passes.file_units(ms, REL, STRIP) == [])
        try:
            staging.stage_edits(db, manuscript["id"], "all-hidden", REL, STRIP,
                                [{"n": 1, "new": "x", "why": "w"}])
            raised = ""
        except ValueError as err:
            raised = str(err)
        check("...so nothing is staged on a hidden line", "out of range" in raised,
              raised)
        check("...and a lens reads no line, not the whole file",
              "Take 1" not in lenses.strip_text(manuscript, REL, STRIP))
        layout.write_text(json.dumps(LAYOUT))
        try:
            staging.stage_edits(db, manuscript["id"], "tag", REL, STRIP,
                                [{"n": 1, "new": "Cold.[Footnote: a note]", "why": "w"}])
            raised = ""
        except ValueError as err:
            raised = str(err)
        check("a tag never goes into a balloon's words", "tag" in raised, raised)
        rows = staging.stage_edits(db, manuscript["id"], "renum", REL, STRIP,
                                   [{"n": 2, "new": "Then heat it.", "why": "w"}])
        # BOB's line is moved above ANN's and its words given to ANN too:
        # line 1 of the panel is now ANN saying BOB's old words.
        moved = _in_strip("ANN: The kettle is cold.\nBOB: Then warm it.",
                          "BOB: Then warm it.\nANN: Then warm it.")
        try:
            passes.compose_marked_text(moved, rows)
            raised = ""
        except ValueError as err:
            raised = str(err)
        check("a line that took the recorded line's number is not taken for it",
              "no longer matches" in raised, raised)
        then = api._strip_identities(manuscript, REL, STRIP)
        run = {"filter": "f", "metadata": json.dumps({"strip_lines": then})}
        api._stop_moved_strip_lines(manuscript, REL, STRIP, run)
        # Hide the last panel and show the middle one: two lines either way.
        layout.write_text(json.dumps({"panels": {}, "hidden": ["two-cups"]}))
        check("same count, other lines",
              len(api._strip_identities(manuscript, REL, STRIP)) == len(then))
        try:
            api._stop_moved_strip_lines(manuscript, REL, STRIP, run)
            raised = ""
        except ValueError as err:
            raised = str(err)
        check("a filter run whose shown lines moved stops, even at the same count",
              "--again" in raised, raised)
        layout.write_text(json.dumps(LAYOUT))
    paras = ["[Illustration: x]\nANN: I *do* say do.", "BOB: do"]
    within = "[Illustration: x]\nANN: I *do* say "
    check("the cut is found in the whole paragraph's rendering",
          gdocs._occurrence(paras, 1, "do", within) == 1
          and gdocs._occurrence(paras, 2, "do", "BOB: ") == 2)


def test_landing_that_changes_lines_is_stopped() -> None:
    print("a landing that would change a speaker or a panel's lines is stopped")
    row = {"id": "t1", "proposed_old": "Then warm it.", "proposed_new": "x",
           "metadata": "{}"}
    for new, says in (("Then warm it.\nANN: Fine.", "would have 3"),
                      ("Then warm it.\n\n[/Strip]", "panel")):
        marked = _in_strip("BOB: Then warm it.",
                           "BOB: " + form_grammar.render_pending("Then warm it.", new))
        try:
            passes.final_text_from_marked(marked, written=[{**row, "proposed_new": new}])
            raised = ""
        except ValueError as err:
            raised = str(err)
        check(f"stopped: {says}", says in raised and "Nothing was landed" in raised,
              raised)
    marked = _in_strip("BOB: Then warm it.",
                       "BOB: " + form_grammar.render_pending("Then warm it.", "Warm it."))
    final, _ = passes.final_text_from_marked(marked, written=[row])
    check("a change of words lands", "BOB: Warm it." in final)


def test_revise_stage_scope() -> None:
    print("revise stage on a strip: live line words only, one form per line")
    with tempfile.TemporaryDirectory() as d:
        ws, db, manuscript, ms, fake = _series(Path(d), "scope")
        out = _stage(db, manuscript, fake, REVISIONS + [
            {"old": "ANN: The kettle", "new": "ANN: A kettle", "note": "prefix"},
            {"old": "HISS", "new": "hiss", "note": "hidden"},
            {"old": "", "new": "BOB: More.", "after": "Later.", "note": "add"},
            {"old": "cold", "new": "freezing", "note": "twice"},
        ])
        notes = {r["note"]: why for r, why in out["failed"]}
        check("three forms written", len(out["written"]) == 3, out)
        check("a speaker prefix is not a unit", "prefix" in notes, notes)
        check("a hidden panel's line is not a unit", "hidden" in notes, notes)
        check("no addition on a strip", "addition" in notes.get("add", ""), notes)
        check("a second form on one line is held",
              "one form at most" in notes.get("twice", ""), notes)
        tab = _tab(fake)
        check("each form sits on its own line in the tab (not the Take's twin, "
              "not the hidden panel's 'No.')",
              "ANN: <<The kettle is cold.>>{{The kettle is ice.}}" in tab
              and "BOB (shout): No.\n" in tab
              and "ANN: <<No.>>{{Not now.}} Not yet." in tab
              and "caption: <<Later.>>{{Much later.}}" in tab
              and tab.count("<<") == 3 and "## Take 1\ncasting" in tab, tab)
        check("the file is untouched", (ms / REL).read_text() == STRIP)


def test_strip_editor_methods_and_merge() -> None:
    print("stripForms, ruleForm and mergeStrip: rule on balloons, merge, layout kept")
    with tempfile.TemporaryDirectory() as d:
        ws, db, manuscript, ms, fake = _series(Path(d), "editor")
        _stage(db, manuscript, fake)
        out = _comic(ws, fake, "stripForms")
        check("the links: Doc, tab and the Merge forms page on this tab",
              out["docUrl"] and out["tabUrl"]
              and out["formsUrl"] == f"#book/forms:{REL}", out)
        forms = out["forms"]
        check("three forms, in the tab's order, each on its line",
              [(f["panel"], f["n"], f["speaker"], f["old"], f["new"]) for f in forms] == [
                  ("kitchen-dawn", 0, "ANN", "The kettle is cold.", "The kettle is ice."),
                  ("two-cups", 0, "ANN", "No.", "Not now."),
                  ("two-cups", 1, "", "Later.", "Much later.")], forms)
        check("the contract's keys exactly",
              set(forms[0]) == {"id", "panel", "n", "speaker", "old", "new",
                                "origin", "ruling"} and forms[0]["origin"] == "harvest"
              and forms[0]["ruling"] is None, forms[0])
        ids = {f["old"]: f["id"] for f in forms}
        r = _comic(ws, fake, "ruleForm", id=ids["The kettle is cold."], verdict="accept")
        check("an acceptance is held", r["ruling"] == {"verdict": "accept", "text": None}, r)
        r = _comic(ws, fake, "ruleForm", id=ids["No."], verdict="decline")
        check("a decline is held", r["ruling"]["verdict"] == "decline", r)
        r = _comic(ws, fake, "ruleForm", id=ids["No."], verdict=None)
        check("verdict null takes it back", r["ruling"] is None, r)
        _comic(ws, fake, "ruleForm", id=ids["No."], verdict="decline")
        for bad, says in (("Much\nlater.", "one line"), ("", "needs words")):
            try:
                _comic(ws, fake, "ruleForm", id=ids["Later."], verdict="edit", text=bad)
                raised = ""
            except ValueError as err:
                raised = str(err)
            check(f"an edit that would break the line is not held ({says})",
                  says in raised, raised)
        r = _comic(ws, fake, "ruleForm", id=ids["Later."], verdict="edit",
                   text="Much, much later.")
        check("an edit is held, as the Merge forms page holds it",
              r["ruling"] == {"verdict": "edit", "text": "Much, much later."}, r)
        thread = db.one("SELECT metadata FROM doc_threads WHERE id = ?", (ids["Later."],))
        check("in the thread's page_ruling",
              json.loads(thread["metadata"])[forms_page.RULING_KEY]["verdict"] == "edit")

        with _google(fake), contextlib.redirect_stdout(io.StringIO()):
            listing = forms_page.dispatch("list", {"manuscript": "book"},
                                          workspace=str(ws))
        cards = {f["old"]: f for g in listing["files"] for f in g["forms"]}
        card = cards["No."]
        check("the Merge forms page lists strip forms with panel and speaker, the "
              "line as the passage",
              card["strip"] == {"panel": 3, "key": "two-cups", "n": 0,
                                "speaker": "ANN", "kind": "speech"}
              and card["prefix"] == "ANN: " and card["suffix"] == " Not yet.", card)

        layout_before = comic.layout_path(ms, STEM).read_text()
        merged = _comic(ws, fake, "mergeStrip")
        check("merged", merged["stopped"] is None and merged["accepted"] == 1
              and merged["modified"] == 1 and merged["declined"] == 1, merged)
        text = (ms / REL).read_text()
        check("only the ruled words changed; the declined line and the hidden "
              "panel stand",
              _lines(text) == _lines(
                  _in_strip("ANN: The kettle is cold.", "ANN: The kettle is ice.")
                  .replace("caption: Later.", "caption: Much, much later.")), text)
        check("the line identities did not change, so the layout still fits",
              comic.shape(text) == comic.shape(STRIP)
              and comic.layout_path(ms, STEM).read_text() == layout_before)
        check("the forms are gone from the editor", _comic(ws, fake, "stripForms")["forms"] == [])


def test_merge_stops_on_a_changed_speaker() -> None:
    print("merge stops when the tab changed a line's speaker")
    with tempfile.TemporaryDirectory() as d:
        ws, db, manuscript, ms, fake = _series(Path(d), "speaker")
        _stage(db, manuscript, fake)
        for f in _comic(ws, fake, "stripForms")["forms"]:
            _comic(ws, fake, "ruleForm", id=f["id"], verdict="accept")
        tab = next(t for t in fake.tabs if t["id"] == "tab-2")
        head, mark, body = tab["body"].partition("[Strip:")
        tab["body"] = head + mark + body.replace("BOB: Then warm it.", "ANN: Then warm it.")
        merged = _comic(ws, fake, "mergeStrip")
        check("stopped, said plainly", merged["stopped"] == "strip"
              and "panel 1, line 2 is said by BOB and would be said by ANN"
              in merged["message"], merged)
        check("nothing landed", (ms / REL).read_text() == STRIP)


def test_no_doc() -> None:
    print("stripForms with no Doc: empty forms, null links, no Google call")
    with tempfile.TemporaryDirectory() as d:
        ws, db, manuscript, ms, _ = _series(Path(d), "nodoc", doc=False)
        out = _comic(ws, None, "stripForms")
        check("empty and null", out["forms"] == [] and out["docUrl"] is None
              and out["tabUrl"] is None, out)


def main() -> int:
    for t in (test_units_are_live_line_words, test_staging_door_on_a_strip,
              test_review_findings,
              test_landing_that_changes_lines_is_stopped, test_revise_stage_scope,
              test_strip_editor_methods_and_merge, test_merge_stops_on_a_changed_speaker,
              test_no_doc):
        t()
    print(f"\n{PASSED} checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
