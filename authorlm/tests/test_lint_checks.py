"""Individual `lint.check_*` helpers encode ratified style laws that
`write propose` can refuse as errors.

`test_api.check_lint` exercises delta / mark_changes / reading_grade through
the report seam. The per-law matchers — What-openers, term-in-definition,
em-dash stacks, this-not-that carve-outs, overlap runs, and redefinition —
had no direct unit coverage, so a regex drift could weaken an error gate
or flood warnings without a failing suite.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from authorlm import lint


def check(label: str, cond: bool, detail: object = "") -> None:
    status = "ok" if cond else "FAIL"
    print(f"  [{status}] {label}"
          + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        raise AssertionError(label)


def _codes(findings) -> list[str]:
    return [f.code for f in findings]


def test_what_opener() -> None:
    hits = lint.check_what_opener([
        "## What Is Ground",
        "What follows is the claim.",
        "The question is what remains.",
    ])
    check("heading is skipped even when it starts with What",
          all(f.unit != 1 for f in hits), _codes(hits))
    check("prose What-opener is an error",
          any(f.code == "what-opener" and f.severity == "error"
              and f.unit == 2 for f in hits),
          [(f.unit, f.code, f.severity) for f in hits])
    check("mid-sentence 'what' is not an opener",
          all(f.unit != 3 for f in hits), _codes(hits))


def test_term_in_definition() -> None:
    hits = lint.check_term_in_definition([
        "A Monad is a simple substance that is a Monad.",
        "A Monad is a simple substance without parts.",
        "Ground names the condition of appearance.",
    ])
    check("circular definition is an error naming the term",
          any(f.code == "term-in-definition" and f.severity == "error"
              and f.ref == "Monad" for f in hits),
          [(f.ref, f.message) for f in hits])
    check("clean definition is silent",
          all("without parts" not in f.quote for f in hits))
    check("non-definitional 'names' without restating the subject is silent",
          all(f.unit != 3 for f in hits), _codes(hits))


LAW = ("Em dashes are welcome as long as they are used to explain "
       "something inline and the explanation is expendable. Never stack "
       "multiple em-dash pairs in one sentence.")


def test_em_dashes() -> None:
    hits = lint.check_em_dashes([
        "A claim — with one aside — stands.",
        "A claim with a single dash — and its explanation.",
        "No dash here."])
    check("every sentence with an em-dash is a warning, one per sentence",
          [(f.unit, f.code, f.severity) for f in hits]
          == [(1, "em-dash", "warning"), (2, "em-dash", "warning")],
          [(f.unit, f.code, f.severity) for f in hits])
    check("the warning quotes the law in the owner's words",
          all(LAW in f.message for f in hits), hits[0].message)
    check("a pair: the words between the dashes are named",
          hits[0].ref == "with one aside" and
          "«with one aside»" in hits[0].message, hits[0].ref)
    check("a single dash: the words after it are named",
          hits[1].ref == "and its explanation", hits[1].ref)
    check("the sentence is quoted whole",
          hits[0].quote == "A claim — with one aside — stands.")
    second = lint.check_em_dashes([
        "A claim — with one aside — and a second — begun."])
    check("a pair and a further dash is a stack: one finding, an error",
          [(f.code, f.severity) for f in second]
          == [("em-dash-stack", "error")],
          [(f.code, f.severity) for f in second])
    stacked = lint.check_em_dashes([
        "A — one — B — two — C — three — D."])
    check("stacked pairs are an error that quotes the law, with each "
          "aside named",
          [(f.code, f.severity) for f in stacked]
          == [("em-dash-stack", "error")] and LAW in stacked[0].message
          and stacked[0].ref == "one | two | three",
          [(f.code, f.severity, f.ref, f.message) for f in stacked])
    report = lint.lint_text("A claim — with one aside — stands.")
    check("a warning is never an error: nothing for write propose to "
          "stop on", report.errors == []
          and [f.code for f in report.warnings] == ["em-dash"],
          report.codes())
    check("the rendered report prints the warning with its sentence",
          "[warn] ¶1 em-dash:" in lint.render(report)
          and "«A claim — with one aside — stands.»" in lint.render(report),
          lint.render(report))
    ascii_stack = lint.check_em_dashes([
        "A -- one -- B -- two -- C -- three -- D."])
    check("ASCII ' -- ' stacks the same way",
          any(f.code == "em-dash-stack" for f in ascii_stack),
          [(f.code, f.message) for f in ascii_stack])


def test_this_not_that_carveouts() -> None:
    bad = lint.check_this_not_that([
        "It is not appearance, but reality itself."])
    check("'not X but Y' is a warning",
          any(f.code == "this-not-that" and f.severity == "warning"
              for f in bad),
          [(f.severity, f.message) for f in bad])
    ok = lint.check_this_not_that([
        "It is not only appearance, but also reality itself.",
        "It is not merely a sign, but rather a cause."])
    check("'not only/just/merely … but also/rather' carve-outs stay silent",
          ok == [], [(f.message,) for f in ok])
    tail = lint.check_this_not_that([
        "Call it a cause, not a mere sign."])
    check("'X, not Y' tail is info",
          any(f.code == "this-not-that" and f.severity == "info"
              for f in tail),
          [(f.severity, f.message) for f in tail])


def test_sentence_length() -> None:
    short = " ".join(["word"] * 40) + "."
    long = " ".join(["word"] * 41) + "."
    hits = lint.check_sentence_length([short, long], limit=40)
    check("exactly at the limit is silent",
          all(f.unit != 1 for f in hits), _codes(hits))
    check("one word over the limit warns",
          any(f.code == "long-sentence" and f.severity == "warning"
              and f.unit == 2 for f in hits),
          [(f.unit, f.message) for f in hits])


def test_overlap_and_redefinition() -> None:
    phrase = ("the spiritual realm equally existent with the corporeal "
              "realm today")
    # 8+ word verbatim run across files.
    units = [f"Elsewhere we said {phrase} and moved on."]
    corpus = {"01-prior.md": [f"Open with {phrase} before the turn."]}
    overlaps = lint.check_overlap(units, corpus, n=8)
    check("verbatim eight-word run is an overlap error",
          any(f.code == "overlap" and f.severity == "error"
              and "01-prior.md" in f.message for f in overlaps),
          [(f.message, f.ref) for f in overlaps])

    # Citation boilerplate is not copying: a footnote definition repeats
    # the cited work's form, and its label must not leak in as a word.
    cite = ("[^W7]: Whitehead, *Process and Reality*, Category of "
            "Explanation xii, p. 35.")
    corpus = {"whitehead.md": [
        "Becoming is concrescence.[^W3]",
        "[^W3]: Whitehead, *Process and Reality*, Category of "
        "Explanation xii, p. 35. See the gloss."]}
    for unit in (cite, f"Prose first.\n{cite}",
                 "Becoming is concrescence.[^W7]\n" + cite):
        hits = lint.check_overlap([unit], corpus, n=8)
        check(f"footnote citation is not an overlap: {unit[:30]!r}",
              hits == [], [f.quote for f in hits])

    # A quotation of the book, in straight or curly quotes, is not copying.
    corpus = {"sermons_new.md": [
        "Call it the Being upon which all Becoming may rest, and stop."]}
    for q in ('"the Being upon which all Becoming may rest."',
              "“the Being upon which all Becoming may rest.”"):
        hits = lint.check_overlap(
            [f"Sermon One calls The Dharma {q} It goes on."], corpus, n=8)
        check(f"quoted passage is not an overlap: {q[:2]!r}",
              hits == [], [f.quote for f in hits])

    # Prose copying outside quotes is still caught, even beside a quote
    # and a footnote anchor.
    corpus = {"02-choice.md": [
        "Habit is the repetition and recombination of choices already "
        "made, nothing more."]}
    unit = ('He calls it "a rest".[^C1] Habit is the repetition and '
            "recombination of choices already made, he says.")
    hits = lint.check_overlap([unit], corpus, n=8)
    check("unquoted copied prose is still an overlap error",
          any(f.severity == "error" and (
              "the repetition and recombination of choices already made"
              in f.quote) for f in hits), [f.quote for f in hits])

    redefs = lint.check_redefinition(
        ["A Monad is a simple substance without parts."],
        [("Monad", "01-prior.md"), ("Ground", "02-other.md")],
        this_file="03-here.md")
    check("defining a foreign concept is a redefinition finding",
          any(f.code == "redefinition" and "01-prior.md" in f.message
              for f in redefs),
          [(f.code, f.message) for f in redefs])
    same = lint.check_redefinition(
        ["A Monad is a simple substance without parts."],
        [("Monad", "03-here.md")],
        this_file="03-here.md")
    check("redefining in the introducing file is silent",
          same == [], [(f.message,) for f in same])


def test_a_displaced_law_takes_its_check_with_it() -> None:
    what = {"statement": "Don't start sentences with the word 'what'", "displaced_by": []}
    that = {"statement": "State each side on its own terms; don't use 'this not that' language.",
            "displaced_by": []}
    other = {"statement": "Prefer short sentences.", "displaced_by": []}
    check("laws in force keep their checks",
          lint.displaced_checks([what, that, other]) == frozenset())
    sermons = [{**what, "displaced_by": ["se-1"]}, that, other]
    check("a file whose guide displaces the 'what' law is not held to what-opener",
          lint.displaced_checks(sermons) == frozenset({"what-opener"}))
    check("a book with no such law keeps the check",
          lint.displaced_checks([other]) == frozenset())
    check("a nearer law in force that restates it keeps the check",
          lint.displaced_checks([what, {**what, "displaced_by": ["se-1"]}]) == frozenset())
    named = {"statement": "Keep the preacher's cadence.", "displaced_by": [],
             "overrides": "se-9, lint:what-opener"}
    check("a law in force that names lint:what-opener displaces the check",
          lint.displaced_checks([named, other]) == frozenset({"what-opener"}))
    check("a displaced law's own lint: link does not count",
          lint.displaced_checks([{**named, "displaced_by": ["se-2"]}]) == frozenset())
    text = "What then have we said? That is not perfection, but death."
    codes = {f.code for f in lint.lint_text(text).findings}
    check("unscoped, both checks fire", {"what-opener", "this-not-that"} <= codes, codes)
    codes = {f.code for f in lint.lint_text(
        text, skip=lint.displaced_checks(sermons)).findings}
    check("scoped, the displaced law's check is silent and the other still fires",
          "what-opener" not in codes and "this-not-that" in codes, codes)


def main() -> None:
    for t in (test_what_opener, test_term_in_definition, test_em_dashes,
              test_this_not_that_carveouts, test_sentence_length,
              test_overlap_and_redefinition,
              test_a_displaced_law_takes_its_check_with_it):
        print(f"{t.__name__}:")
        t()
    print("ALL CHECKS PASSED")


if __name__ == "__main__":
    main()
