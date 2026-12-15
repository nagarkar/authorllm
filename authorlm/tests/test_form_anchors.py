"""Forms found by their words, staged beside other forms, and reconciled
(`api.stage_revisions`, `gdocs.in_place_view`, `gdocs.unpaired_forms`,
`gdocs.reconcile_forms`, `revise reconcile`).

Source: the owner's decision of 2026-12-14, in chat. On where an
addition goes: "where are you inserting them cannot be based on paragraph
numbers... It should be based on what was the text prior to that, which
section was this in". On reconciliation: "every time we have an
opportunity to read what's in the tab and what's in the database, we
should probably do a reconciliation to check if any forms are outdated".
Pinned here:
  - an addition is staged `after` some words of a paragraph, and every
    record keeps that paragraph's text and the heading above it;
  - a tab with open forms takes new ones beside them; only a collision
    is declined, and the open forms stay as they were;
  - a tab edited outside its forms takes nothing, naming the resolve;
  - reconcile names a drifted replacement and a drifted addition with the
    closest paragraph now, and changes nothing;
  - additions pair with their records by the paragraph they follow, not
    by count, with two producers in one tab.

Hermetic: Google is the `_SurgicalDocFake` from test_passes.py; no
network, no model.
Run: python3 tests/test_form_anchors.py
"""
from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

from test_passes import _outside_fixture  # noqa: E402
from test_forms_page import _google  # noqa: E402

from authorlm import api, gdocs  # noqa: E402
from authorlm.cli import main as cli_main  # noqa: E402

PASSED = 0


def check(label: str, condition: bool, context: object = "") -> None:
    global PASSED
    assert condition, f"FAIL: {label}\n{context}"
    PASSED += 1
    print(f"  ok: {label}")


ESSAY = ("# Topic\n\n"
         "## First part\n\n"
         "Alpha opens the first part.\n\n"
         "Beta is to be replaced.\n\n"
         "## Second part\n\n"
         "Gamma opens the second part.\n\n"
         "Delta is to be kept after all.\n\n"
         "Omega closes.\n")


def _meta(db, tid: str) -> dict:
    return json.loads(db.one("SELECT metadata FROM doc_threads WHERE id = ?",
                             (tid,))["metadata"])


def _state(db, tid: str) -> str:
    return db.one("SELECT state FROM doc_threads WHERE id = ?",
                  (tid,))["state"]


def after_places_an_addition(root: Path) -> None:
    print("A: additions by their words:")
    db, man, ms, fake = _outside_fixture(root, "after-ws", ESSAY)
    out = api.stage_revisions(db, man, "solo.md", [
        {"old": "", "new": "Added after gamma.", "after": "Gamma opens"},
        {"old": "", "new": "By number.", "anchor_paragraph": 3},
        {"old": "Delta is to be kept", "new": "Delta is kept"},
        {"old": "", "new": "Ambiguous.", "after": "opens the"},
        {"old": "", "new": "Nowhere.", "after": "no such words"},
        {"old": "Omega", "new": "x", "after": "Gamma"},
    ], "ytlm", fake, fake)
    whys = {r["new"]: why for r, why in out["failed"]}
    tab = fake.tab_text("solo.md")
    check("an addition staged `after` some words lands after that "
          "paragraph",
          "Gamma opens the second part.\n{{Added after gamma.}}\n" in tab,
          tab)
    by_new = {w["new"]: w for w in out["written"]}
    gm = _meta(db, by_new["Added after gamma."]["id"])
    check("...its record keeps the paragraph's words and the heading above "
          "it, and the number it was counted as",
          gm["anchor_text"] == "Gamma opens the second part."
          and gm["anchor_heading"] == "Second part"
          and gm["anchor_paragraph"] == 6, gm)
    nm = _meta(db, by_new["By number."]["id"])
    check("an anchor_paragraph alone is turned into the paragraph's words "
          "at staging",
          nm["anchor_text"] == "Alpha opens the first part."
          and nm["anchor_heading"] == "First part"
          and "Alpha opens the first part.\n{{By number.}}\n" in tab, nm)
    rm = _meta(db, by_new["Delta is kept"]["id"])
    check("a replacement keeps the heading above it too",
          rm["anchor_heading"] == "Second part" and "anchor_text" not in rm,
          rm)
    check("`after` in several paragraphs fails, naming them",
          "paragraphs 3, 6" in whys["Ambiguous."]
          and "quote more" in whys["Ambiguous."], whys)
    check("`after` in no paragraph fails, and `after` on a replacement "
          "fails",
          "not found" in whys["Nowhere."] and "for an addition" in whys["x"],
          whys)


def staged_beside_open_forms(root: Path) -> None:
    print("B: a tab with open forms takes new ones beside them:")
    db, man, ms, fake = _outside_fixture(root, "beside-ws", ESSAY)
    first = api.stage_revisions(db, man, "solo.md", [
        {"old": "Beta is to be replaced.", "new": "Beta, replaced."},
        {"old": "", "new": "Ytlm's addition.", "after": "Gamma opens"},
    ], "ytlm", fake, fake)
    assert len(first["written"]) == 2, first
    before = fake.tab_text("solo.md")
    second = api.stage_revisions(db, man, "solo.md", [
        {"old": "Delta is to be kept", "new": "Delta is kept"},
        {"old": "Beta is to be", "new": "Beta shall be"},
        {"old": "", "new": "After beta.", "after": "Beta is to be"},
        {"old": "", "new": "Harvest's addition.", "after": "Gamma opens"},
    ], "harvest", fake, fake)
    tab = fake.tab_text("solo.md")
    whys = {r["new"]: why for r, why in second["failed"]}
    check("the revisions that collide with nothing go in, marked in place",
          second["in_place"] and len(second["written"]) == 2
          and "<<Delta is to be kept>>{{Delta is kept}} after all." in tab
          and "{{Harvest's addition.}}" in tab, tab)
    check("...a replacement overlapping an open form is declined, naming "
          "it",
          "overlaps an open form" in whys["Beta shall be"]
          and "Beta is to be replaced." in whys["Beta shall be"], whys)
    check("...an addition after a paragraph holding an open form is "
          "declined",
          "holds an open form" in whys["After beta."], whys)
    check("...the open forms are untouched, and a second addition after the "
          "same paragraph goes after the first",
          "<<Beta is to be replaced.>>{{Beta, replaced.}}" in tab
          and tab.index("{{Ytlm's addition.}}")
          < tab.index("{{Harvest's addition.}}")
          and all(_state(db, w["id"]) == "written"
                  for w in first["written"])
          and len(tab) > len(before), tab)
    check("...the file is untouched and every form has its record",
          (ms / "solo.md").read_text() == ESSAY
          and api.reconcile_revisions(db, man, "solo.md", fake,
                                      fake)["clean"], tab)
    res = api.resolve_revisions(db, man, "solo.md", "harvest", fake, fake,
                                rulings=None)
    local = (ms / "solo.md").read_text()
    check("harvest's resolve lands its own forms and leaves ytlm's in the "
          "tab",
          res["landed"] and "Delta is kept after all." in local
          and "Harvest's addition." in local and "Ytlm's" not in local
          and "<<Beta is to be replaced.>>{{Beta, replaced.}}"
          in fake.tab_text("solo.md"), local + fake.tab_text("solo.md"))


def edited_outside_forms_holds(root: Path) -> None:
    print("B: a tab edited outside its forms takes nothing:")
    db, man, ms, fake = _outside_fixture(root, "edited-ws", ESSAY)
    api.stage_revisions(db, man, "solo.md", [
        {"old": "Beta is to be replaced.", "new": "Beta, replaced."},
    ], "ytlm", fake, fake)
    fake.edit("tab-2", "Omega closes.", "Omega closes, edited in the Doc.")
    tab = fake.tab_text("solo.md")
    held = api.stage_revisions(db, man, "solo.md", [
        {"old": "Delta is to be kept", "new": "Delta is kept"},
    ], "harvest", fake, fake)
    why = held["failed"][0][1] if held["failed"] else ""
    check("every revision is held, the reason naming the edit and the "
          "resolve that brings it home",
          not held["written"] and len(held["failed"]) == 1
          and "edited outside its open forms" in why
          and "revise resolve solo.md --origin ytlm" in why
          and fake.tab_text("solo.md") == tab
          and "Omega closes.\n" in (ms / "solo.md").read_text(), why)


def edited_locally_declines_that_paragraph(root: Path) -> None:
    print("B: a paragraph edited in the file takes no form until a push:")
    db, man, ms, fake = _outside_fixture(root, "local-ws", ESSAY)
    gdocs.push_doc(db, man, "solo.md", service=fake, docs_service=fake)
    api.stage_revisions(db, man, "solo.md", [
        {"old": "Beta is to be replaced.", "new": "Beta, replaced."},
    ], "ytlm", fake, fake)
    (ms / "solo.md").write_text(ESSAY.replace(
        "Omega closes.", "Omega closes, edited in the file."))
    out = api.stage_revisions(db, man, "solo.md", [
        {"old": "Delta is to be kept", "new": "Delta is kept"},
        {"old": "Omega closes, edited", "new": "Omega, edited"},
    ], "harvest", fake, fake)
    whys = {r["new"]: why for r, why in out["failed"]}
    check("a revision on an untouched paragraph goes in; one on the "
          "locally edited paragraph is declined, saying why",
          [w["new"] for w in out["written"]] == ["Delta is kept"]
          and "edited in the file" in whys["Omega, edited"]
          and "<<Delta is to be kept>>" in fake.tab_text("solo.md"),
          str(out))


def reconcile_names_drift(root: Path) -> None:
    print("D: reconcile names what drifted:")
    db, man, ms, fake = _outside_fixture(root, "drift-ws", ESSAY)
    out = api.stage_revisions(db, man, "solo.md", [
        {"old": "Delta is to be kept after all.", "new": "Delta, changed."},
        {"old": "", "new": "After gamma.", "after": "Gamma opens"},
        {"old": "Beta is to be replaced.", "new": "Beta, replaced."},
    ], "ytlm", fake, fake)
    ids = {w["new"]: w["id"] for w in out["written"]}
    clean = api.reconcile_revisions(db, man, "solo.md", fake, fake)
    check("a freshly staged tab reconciles clean",
          clean["clean"] and gdocs.reconcile_lines(clean)[0].endswith(
              "nothing drifted."), clean)
    # The author edits the file while the forms are out: Delta's sentence
    # and the paragraph the addition follows both move a little.
    edited = (ESSAY.replace("Delta is to be kept after all.",
                            "Delta is, after all, to be kept.")
              .replace("Gamma opens the second part.",
                       "Gamma now opens the second part."))
    (ms / "solo.md").write_text(edited)
    rows_before = db.all("SELECT id, state, metadata FROM doc_threads")
    rep = api.reconcile_revisions(db, man, "solo.md", fake, fake)
    by_id = {d["id"]: d for d in rep["drifted"]}
    d_rep = by_id.get(ids["Delta, changed."])
    d_ins = by_id.get(ids["After gamma."])
    check("a replacement whose old text left the file is drifted, with the "
          "closest sentences now, their score and section",
          d_rep is not None and d_rep["kind"] == "replace"
          and d_rep["origin"] == "ytlm" and d_rep["where"] == "file"
          and d_rep["candidate"]["span"] == "Delta is, after all, to be kept."
          and d_rep["candidate"]["heading"] == "Second part"
          and 0.5 <= d_rep["candidate"]["score"] < 1, rep)
    check("an addition whose paragraph changed is drifted, with the "
          "paragraph that reads most like it now",
          d_ins is not None and d_ins["kind"] == "insert"
          and d_ins["text"] == "Gamma opens the second part."
          and d_ins["candidate"]["paragraph"]
          == "Gamma now opens the second part."
          and d_ins["candidate"]["number"] == 6, rep)
    check("...the untouched replacement is not drifted, and reconcile "
          "changed nothing",
          ids["Beta, replaced."] not in by_id and len(rep["drifted"]) == 2
          and [dict(r) for r in db.all(
              "SELECT id, state, metadata FROM doc_threads")]
          == [dict(r) for r in rows_before]
          and (ms / "solo.md").read_text() == edited, rep)
    lines = gdocs.reconcile_lines(rep)
    check("the report reads as lines naming each record and how to move it",
          any("drifted" in ln and ids["Delta, changed."] in ln
              and "Closest now" in ln for ln in lines)
          and any("revise withdraw" in ln for ln in lines), lines)
    buf = io.StringIO()
    with _google(fake), contextlib.redirect_stdout(buf):
        cli_main(["--workspace", str(root / "drift-ws"), "revise",
                  "reconcile", "solo.md", "--origin", "ytlm", "--json"])
    got = json.loads(buf.getvalue())
    check("`revise reconcile --json` prints the same report",
          {d["id"] for d in got["drifted"]} == set(by_id), got)
    # Restage the drifted replacement: withdraw it, stage it again.
    gone = api.withdraw_revisions(db, man, "solo.md", "ytlm", fake, fake,
                                  ids=[ids["Delta, changed."]])
    check("withdrawing one drifted record takes out its form alone",
          [g["id"] for g in gone] == [ids["Delta, changed."]]
          and "<<Delta" not in fake.tab_text("solo.md")
          and "<<Beta is to be replaced.>>" in fake.tab_text("solo.md")
          and _state(db, ids["Beta, replaced."]) == "written",
          fake.tab_text("solo.md"))


def restage_after_drift(root: Path) -> None:
    print("D: a drifted addition is withdrawn and staged again in place:")
    db, man, ms, fake = _outside_fixture(root, "restage-ws", ESSAY)
    a = api.stage_revisions(db, man, "solo.md", [
        {"old": "", "new": "Ytlm after gamma.", "after": "Gamma opens"},
        {"old": "Omega closes.", "new": "Omega, redone."},
    ], "ytlm", fake, fake)
    api.stage_revisions(db, man, "solo.md", [
        {"old": "Delta is to be kept", "new": "Delta is kept"},
    ], "harvest", fake, fake)
    ins_id = a["written"][0]["id"]
    # The author rewords the paragraph ytlm's addition follows, in the
    # tab; harvest's resolve brings that edit home.
    fake.edit("tab-2", "Gamma opens the second part.",
              "Gamma, reworded, opens the second part.")
    res = api.resolve_revisions(db, man, "solo.md", "harvest", fake, fake)
    assert res["landed"], res
    rep = api.reconcile_revisions(db, man, "solo.md", fake, fake)
    drift = [d for d in rep["drifted"] if d["id"] == ins_id]
    check("the addition whose paragraph the author reworded is drifted, in "
          "the file and the tab, with the reworded paragraph as candidate",
          len(drift) == 1 and drift[0]["where"] == "both"
          and drift[0]["candidate"]["paragraph"]
          == "Gamma, reworded, opens the second part.", rep)
    api.withdraw_revisions(db, man, "solo.md", "ytlm", fake, fake,
                           ids=[ins_id])
    again = api.stage_revisions(db, man, "solo.md", [
        {"old": "", "new": "Ytlm after gamma.",
         "after": drift[0]["candidate"]["paragraph"]},
    ], "ytlm", fake, fake)
    tab = fake.tab_text("solo.md")
    check("...staged again against the current words, it goes in beside "
          "ytlm's other open form, which stays as it was",
          again["in_place"] and len(again["written"]) == 1
          and "Gamma, reworded, opens the second part.\n"
              "{{Ytlm after gamma.}}" in tab
          and "<<Omega closes.>>{{Omega, redone.}}" in tab
          and api.reconcile_revisions(db, man, "solo.md", fake,
                                      fake)["clean"], tab)


def insertions_pair_by_anchor(root: Path) -> None:
    print("D: additions pair by the paragraph they follow:")
    db, man, ms, fake = _outside_fixture(root, "pair-ws", ESSAY)
    a = api.stage_revisions(db, man, "solo.md", [
        {"old": "", "new": "Ytlm after gamma.", "after": "Gamma opens"},
    ], "ytlm", fake, fake)
    b = api.stage_revisions(db, man, "solo.md", [
        {"old": "", "new": "Harvest after alpha.", "after": "Alpha opens"},
    ], "harvest", fake, fake)
    ytlm_id, harvest_id = a["written"][0]["id"], b["written"][0]["id"]
    check("two producers' additions are both in the tab, each paired",
          b["in_place"] and not gdocs.unpaired_forms(
              db, man, "solo.md", gdocs.tab_marked_markdown(
                  db, man, "solo.md", fake, fake)["marked"])["records"],
          fake.tab_text("solo.md"))
    # The author deletes ytlm's addition, and rewords harvest's.
    fake.edit("tab-2", "{{Ytlm after gamma.}}\n", "")
    fake.edit("tab-2", "{{Harvest after alpha.}}",
              "{{Harvest's words, reworded.}}")
    marked = gdocs.tab_marked_markdown(db, man, "solo.md", fake,
                                       fake)["marked"]
    lone = gdocs.unpaired_forms(db, man, "solo.md", marked)
    check("the record left without its form is ytlm's, not the older one "
          "by count: harvest's reworded form still pairs by its anchor",
          [r["id"] for r in lone["records"]] == [ytlm_id]
          and not lone["forms"], lone)
    gone = api.withdraw_revisions(db, man, "solo.md", "ytlm", fake, fake)
    check("...so withdrawing ytlm closes its record and leaves harvest's "
          "open",
          [g["id"] for g in gone] == [ytlm_id]
          and _state(db, harvest_id) == "written", gone)


TWINS = ("# Twins\n\n"
         "Kappa sees. Then more. Kappa sees again.\n\n"
         "Twin line.\n\n"
         "Gamma opens the middle.\n\n"
         "Twin line.\n\n"
         "Omega closes.\n")


def resolve_leaves_other_additions(root: Path) -> None:
    print("review: a resolve pairs only its own additions:")
    db, man, ms, fake = _outside_fixture(root, "theirs-ws", ESSAY)
    api.stage_revisions(db, man, "solo.md", [
        {"old": "", "new": "An added sentence about gamma.",
         "after": "Gamma opens"}], "ytlm", fake, fake)
    api.stage_revisions(db, man, "solo.md", [
        {"old": "", "new": "An added sentence about delta.",
         "after": "Gamma opens"}], "harvest", fake, fake)
    fake.edit("tab-2", "{{An added sentence about gamma.}}\n", "")
    res = api.resolve_revisions(db, man, "solo.md", "ytlm", fake, fake)
    local = (ms / "solo.md").read_text()
    check("ytlm's deleted addition is declined, and harvest's similar "
          "addition is neither claimed nor landed",
          [r["verdict"] for r in res["revisions"]] == ["declined"]
          and "about delta" not in local
          and "{{An added sentence about delta.}}" in fake.tab_text(
              "solo.md"), str(res) + local)

    db, man, ms, fake = _outside_fixture(root, "inside-ws", ESSAY)
    api.stage_revisions(db, man, "solo.md", [
        {"old": "", "new": "Short line.", "after": "Gamma opens"}],
        "ytlm", fake, fake)
    api.stage_revisions(db, man, "solo.md", [
        {"old": "", "new": "A much longer paragraph of other words, which "
                           "quotes Short line. somewhere far along it.",
         "after": "Alpha opens"}], "harvest", fake, fake)
    fake.edit("tab-2", "{{Short line.}}\n", "")
    res = api.resolve_revisions(db, man, "solo.md", "ytlm", fake, fake)
    check("a deleted addition whose words sit only inside another "
          "producer's open form is declined, not accepted",
          [r["verdict"] for r in res["revisions"]] == ["declined"]
          and "Short line." not in (ms / "solo.md").read_text(), str(res))


def twins_and_occurrences(root: Path) -> None:
    print("review: identical words and repeated paragraphs:")
    db, man, ms, fake = _outside_fixture(root, "twins-ws", TWINS)
    api.stage_revisions(db, man, "solo.md", [
        {"old": "Twin line.", "new": "First twin, changed.",
         "anchor_paragraph": 3},
        {"old": "Kappa sees again.", "new": "Kappa looks again."},
    ], "ytlm", fake, fake)
    out = api.stage_revisions(db, man, "solo.md", [
        {"old": "Twin line.", "new": "Second twin, changed.",
         "anchor_paragraph": 5},
        {"old": "Kappa sees", "new": "Kappa looks"},
    ], "harvest", fake, fake)
    whys = {r["new"]: why for r, why in out["failed"]}
    tab = fake.tab_text("solo.md")
    check("a replacement of the same words another open form replaces, in "
          "another paragraph, is declined",
          "replaces the same words" in whys.get("Second twin, changed.", ""),
          str(out))
    check("a replacement whose own occurrence is clear goes in, though a "
          "later copy of its words sits inside an open form",
          [w["new"] for w in out["written"]] == ["Kappa looks"]
          and tab.startswith("# Twins\n<<Kappa sees>>{{Kappa looks}}. Then "
                             "more. <<Kappa sees again.>>"), tab)

    db, man, ms, fake = _outside_fixture(root, "repeat-ws", TWINS)
    gdocs.push_doc(db, man, "solo.md", service=fake, docs_service=fake)
    api.stage_revisions(db, man, "solo.md", [
        {"old": "Omega closes.", "new": "Omega, redone."}], "ytlm",
        fake, fake)
    (ms / "solo.md").write_text(TWINS.replace("Gamma opens the middle.",
                                              "Gamma, edited, opens it."))
    out = api.stage_revisions(db, man, "solo.md", [
        {"old": "", "new": "After the second twin.", "anchor_paragraph": 5},
    ], "harvest", fake, fake)
    check("in a file edited since the tab was written, a form on a "
          "repeated paragraph is declined: which copy is meant cannot be "
          "told",
          not out["written"]
          and "more than once" in out["failed"][0][1], str(out))


def reworded_addition_pairs_closest(root: Path) -> None:
    print("review: a reworded addition pairs with the record it reads like:")
    db, man, ms, fake = _outside_fixture(root, "reword-ws", ESSAY)
    out = api.stage_revisions(db, man, "solo.md", [
        {"old": "", "new": "First added thought.", "after": "Gamma opens"},
        {"old": "", "new": "Second, quite different, remark.",
         "after": "Gamma opens"},
    ], "ytlm", fake, fake)
    first, second = (w["id"] for w in out["written"])
    fake.edit("tab-2", "{{First added thought.}}\n", "")
    fake.edit("tab-2", "{{Second, quite different, remark.}}",
              "{{Second, quite different, remark, reworded.}}")
    lone = gdocs.unpaired_forms(db, man, "solo.md", gdocs.tab_marked_markdown(
        db, man, "solo.md", fake, fake)["marked"])
    check("the record left alone is the deleted one, not the first at that "
          "paragraph",
          [r["id"] for r in lone["records"]] == [first]
          and not lone["forms"], (lone, first, second))


def main() -> None:
    root = Path(tempfile.mkdtemp(prefix="form-anchors-"))
    for fn in (after_places_an_addition, staged_beside_open_forms,
               edited_outside_forms_holds,
               edited_locally_declines_that_paragraph,
               reconcile_names_drift, restage_after_drift,
               insertions_pair_by_anchor, resolve_leaves_other_additions,
               twins_and_occurrences, reworded_addition_pairs_closest):
        fn(root)
    print(f"OK — {PASSED} form-anchor checks")


if __name__ == "__main__":
    main()
