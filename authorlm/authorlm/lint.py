"""Deterministic prose lint — the checks a harness CAN make without a model.

Every check here encodes a ratified law or a recurring author verdict
(review 2026-09-06 over 69 recorded beat rejections): sentences opening
with "What", "this not that" distinctions, a term inside its own
definition, stacked em-dashes, over-long sentences, reading grade,
verbatim overlap with prose the book already has, and a paragraph that
re-defines a concept another essay introduced, and a term set in italics
once (a borrowed concept: "italic on every use") that later appears in
roman. None of them needs a model
and none of them is a judgment: a finding names the sentence and the law,
and the author (or the critic) decides.

Severity is the only policy this module carries:

- `error`   — a law the text breaks mechanically; `write propose` refuses
              unless overridden with a reason (the override is evidence).
- `warning` — a pattern worth a look that legitimate prose also produces
              ("X, not Y" is ordinary English; the author writes it; an
              em-dash is welcome when its aside is expendable).
- `info`    — a measurement (reading grade) the critic can weigh.

No database access: callers pass the corpus and the concept list in.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field

# ----------------------------------------------------------- data shapes


@dataclass(frozen=True)
class Finding:
    code: str
    severity: str           # error | warning | info
    unit: int               # 1-based paragraph index in the linted text
    quote: str              # the sentence or phrase the finding names
    message: str
    ref: str = ""           # what it points at: a file ¶n, a concept, a law
    line: int = 0           # 1-based line in the file; proof.py sets it

    def key(self) -> tuple[str, str]:
        """Identity for delta comparison: the same fault on the same
        words is the same finding whichever unit it moved to."""
        return (self.code, _flat(self.quote))


@dataclass
class Report:
    findings: list[Finding] = field(default_factory=list)

    @property
    def errors(self) -> list[Finding]:
        return [f for f in self.findings if f.severity == "error"]

    @property
    def warnings(self) -> list[Finding]:
        return [f for f in self.findings if f.severity == "warning"]

    def codes(self) -> list[str]:
        return sorted({f.code for f in self.findings})


# --------------------------------------------------------------- helpers

_ABBREV = ("e.g.", "i.e.", "cf.", "etc.", "vs.", "Dr.", "St.", "Mr.",
           "Mrs.", "Ms.", "No.", "ch.", "pp.", "p.", "vol.")
_SENTENCE_END = re.compile(r"(?<=[.!?])[\"'”’)\]]*\s+(?=[\"'“‘(\[]?[A-Z0-9])")
_WORD = re.compile(r"[A-Za-zÀ-ɏḀ-ỿ'’]+")
_DASH = "—"


def _flat(text: str) -> str:
    return " ".join(text.split())


def paragraphs(text: str) -> list[str]:
    """Blank-line separated units, headings included (a heading is a unit
    the checks mostly skip)."""
    return [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]


def is_heading(unit: str) -> bool:
    first = unit.splitlines()[0].strip()
    return first.startswith("#") or (
        first.startswith("**") and first.endswith("**") and "\n" not in unit)


def sentences(paragraph: str) -> list[str]:
    """A tolerant sentence split. Abbreviations are protected by a
    placeholder; a footnote anchor or closing quote after the period
    stays with its sentence."""
    text = _flat(paragraph)
    for abbrev in _ABBREV:
        text = text.replace(abbrev, abbrev.replace(".", "\x00"))
    parts = _SENTENCE_END.split(text)
    out = []
    for part in parts:
        part = part.replace("\x00", ".").strip()
        if part:
            out.append(part)
    return out


def words(text: str) -> list[str]:
    return _WORD.findall(text)


def _syllables(word: str) -> int:
    w = word.lower().strip("'’")
    if not w:
        return 0
    if len(w) <= 3:
        return 1
    groups = re.findall(r"[aeiouy]+", w)
    count = len(groups)
    if w.endswith("e") and not w.endswith(("le", "ee", "ye")) and count > 1:
        count -= 1
    if w.endswith("ed") and not w.endswith(("ted", "ded")) and count > 1:
        count -= 1
    return max(1, count)


def reading_grade(paragraph: str) -> float | None:
    """Flesch–Kincaid grade level for one paragraph, or None when there is
    too little text to say anything."""
    sents = sentences(paragraph)
    ws = words(paragraph)
    if len(ws) < 12 or not sents:
        return None
    syl = sum(_syllables(w) for w in ws)
    grade = 0.39 * (len(ws) / len(sents)) + 11.8 * (syl / len(ws)) - 15.59
    return round(grade, 1)


def _normalize_words(text: str) -> list[str]:
    return [w.lower().strip("'’") for w in words(text)]


def shingles(text: str, n: int) -> set[tuple[str, ...]]:
    ws = _normalize_words(text)
    return {tuple(ws[i:i + n]) for i in range(0, max(0, len(ws) - n + 1))}


def sha(text: str) -> str:
    return hashlib.sha256(text.strip().encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- checks

_WHAT_OPENER = re.compile(r"^[\"'“‘(\[]*What\b")
_NOT_BUT = re.compile(
    r"\bnot\b(?!\s+(?:only|just|merely|simply)\b)"
    r"(?P<x>[^.;:?!]{1,70}?)"
    r",?\s+\bbut\b(?!\s+(?:also|rather)\b)")
_X_NOT_Y = re.compile(r",\s*(?:and\s+)?not\s+(?:a|an|the|its|their|his|her)?"
                      r"\s*[\w' -]{1,40}[.;]")
_DEFINITION = re.compile(
    r"^(?:A|An|The)\s+(?P<term>[A-Za-z][\w'’-]*(?:\s+[A-Za-z][\w'’-]*){0,2})"
    r"\s+(?:is|are|means|names|denotes)\b(?P<rest>.*)$")


def check_what_opener(units: list[str]) -> list[Finding]:
    out = []
    for i, unit in enumerate(units, 1):
        if is_heading(unit):
            continue
        for s in sentences(unit):
            if _WHAT_OPENER.match(s):
                out.append(Finding(
                    "what-opener", "error", i, s,
                    "sentence opens with 'What' (law: don't start "
                    "sentences with the word 'what')"))
    return out


def check_this_not_that(units: list[str]) -> list[Finding]:
    out = []
    for i, unit in enumerate(units, 1):
        if is_heading(unit):
            continue
        for s in sentences(unit):
            if _NOT_BUT.search(s):
                out.append(Finding(
                    "this-not-that", "warning", i, s,
                    "'not X but Y' shape (law: state each side on its own "
                    "terms, no 'this not that' language) — keep only if "
                    "both sides are stated in full"))
            elif _X_NOT_Y.search(s):
                out.append(Finding(
                    "this-not-that", "info", i, s,
                    "'X, not Y' tail — ordinary English; check it is not "
                    "carrying a distinction the law says to spell out"))
    return out


def check_term_in_definition(units: list[str]) -> list[Finding]:
    out = []
    for i, unit in enumerate(units, 1):
        if is_heading(unit):
            continue
        for s in sentences(unit):
            m = _DEFINITION.match(s)
            if not m:
                continue
            term = m.group("term").strip()
            rest = m.group("rest")
            pattern = re.compile(rf"\b{re.escape(term)}s?\b", re.IGNORECASE)
            if pattern.search(rest):
                out.append(Finding(
                    "term-in-definition", "error", i, s,
                    f"'{term}' appears inside its own definition (law: "
                    f"don't use the term in its definition)", ref=term))
    return out


# The em-dash law in the owner's words (style law se-29c4a9a82d22 as first
# written). The style rule now keeps only the judgment half (an inline,
# expendable explanation); the stacking half is lint's alone (em-dash-stack).
EM_DASH_LAW = ("Em dashes are welcome as long as they are used to explain "
               "something inline and the explanation is expendable. Never "
               "stack multiple em-dash pairs in one sentence.")


def _dash_asides(sentence: str) -> list[str]:
    """The words the sentence's dashes set off: between each pair, and
    after a last unpaired dash to the sentence's end."""
    parts = re.split(f"{_DASH}| -- ", sentence)
    asides = [parts[k] for k in range(1, len(parts) - 1, 2)]
    if len(parts) % 2 == 0:
        asides.append(parts[-1])
    return [a.strip(" .,;:!?\"'“”‘’)") for a in asides if a.strip()]


def check_em_dashes(units: list[str]) -> list[Finding]:
    """Every sentence with an em-dash. One dash or one pair is a
    warning: the law welcomes a dash whose inline explanation is
    expendable, and whether it is expendable is the reader's judgment
    (the chat session's, which stages a form where it is not), so the
    finding names the words the dash sets off (`ref`) and never stops
    anything. Three or more dashes in one sentence is more than one
    pair, a stack, and stays an error. Both quote the law."""
    out = []
    for i, unit in enumerate(units, 1):
        if is_heading(unit):
            continue
        for s in sentences(unit):
            n = s.count(_DASH) + s.count(" -- ")
            asides = _dash_asides(s) if n else []
            if n >= 3:
                out.append(Finding(
                    "em-dash-stack", "error", i, s,
                    f"{n} em-dashes in one sentence, more than one pair "
                    f"(law: {EM_DASH_LAW})", ref=" | ".join(asides)))
            elif n >= 1:
                out.append(Finding(
                    "em-dash", "warning", i, s,
                    "em-dash sets off "
                    + " and ".join(f"«{a}»" for a in asides)
                    + ": leave it if that explains something inline and "
                      f"could be cut; rewrite it if not (law: {EM_DASH_LAW})",
                    ref=" | ".join(asides)))
    return out


def check_sentence_length(units: list[str], limit: int = 40) -> list[Finding]:
    out = []
    for i, unit in enumerate(units, 1):
        if is_heading(unit):
            continue
        for s in sentences(unit):
            n = len(words(s))
            if n > limit:
                out.append(Finding(
                    "long-sentence", "warning", i, s,
                    f"{n} words (law: prefer short sentences; break long "
                    f"periodic constructions)"))
    return out


def check_reading_grade(units: list[str], max_grade: float = 13.0
                        ) -> list[Finding]:
    out = []
    for i, unit in enumerate(units, 1):
        if is_heading(unit):
            continue
        grade = reading_grade(unit)
        if grade is None:
            continue
        severity = "warning" if grade > max_grade else "info"
        out.append(Finding(
            "reading-grade", severity, i, _flat(unit)[:80],
            f"reading grade {grade}" + (
                f" — above the {max_grade:g} ceiling; shorter sentences "
                f"and plainer words bring it down" if severity == "warning"
                else "")))
    return out


def check_overlap(units: list[str], corpus: dict[str, list[str]],
                  n: int = 8) -> list[Finding]:
    """Verbatim n-word overlap between each unit and the corpus, which maps
    a label (file) to its paragraphs. One finding per (unit, file ¶k)
    pair, quoting the longest matched run.

    Eight words is long enough that a match is a sentence the book
    already has, not a shared idiom; a refrain the author repeats on
    purpose is exactly what the override reason records.

    Not copying, so not shingled on the draft side: a footnote definition
    (`[^W7]: Whitehead, *Process and Reality*, p. 35.` — every citation
    of a work repeats its form, and the label leaks in as a word), a
    footnote anchor, and a span in double quotes (a quotation cited from
    the book is a quotation). A shingle never bridges a masked span."""
    index: dict[tuple[str, ...], list[tuple[str, int]]] = {}
    for label, paras in corpus.items():
        for k, para in enumerate(paras, 1):
            for sh in shingles(para, n):
                index.setdefault(sh, []).append((label, k))
    out = []
    for i, unit in enumerate(units, 1):
        ws = _overlap_words(unit)
        hits: dict[tuple[str, int], list[int]] = {}
        for pos in range(0, max(0, len(ws) - n + 1)):
            sh = tuple(ws[pos:pos + n])
            for where in index.get(sh, ()):
                hits.setdefault(where, []).append(pos)
        for (label, k), positions in sorted(hits.items()):
            # the longest contiguous run of matching shingles → phrase
            positions.sort()
            best_start, best_len, run_start, run_len = positions[0], 1, positions[0], 1
            for prev, cur in zip(positions, positions[1:]):
                if cur == prev + 1:
                    run_len += 1
                else:
                    run_start, run_len = cur, 1
                if run_len > best_len:
                    best_start, best_len = run_start, run_len
            phrase = " ".join(ws[best_start:best_start + n + best_len - 1])
            out.append(Finding(
                "overlap", "error", i, phrase,
                f"{n + best_len - 1} words verbatim from {label} ¶{k} — "
                f"the book already says this; cite it or cut it",
                ref=f"{label} ¶{k}"))
    return out


_DOUBLE_QUOTED = re.compile(r"“[^”\n]*”|\"[^\"\n]*\"")


def _overlap_words(unit: str) -> list[str | None]:
    """The unit's words for `check_overlap`, with `None` standing where a
    footnote anchor or a double-quoted span was, so no shingle spans it;
    a footnote definition line yields nothing."""
    prose = "\n".join(line for line in unit.splitlines()
                      if not line.lstrip().startswith("[^"))
    out: list[str | None] = []
    for piece in re.split(f"(?:{_FOOTNOTE.pattern}|{_DOUBLE_QUOTED.pattern})",
                          prose):
        out += _normalize_words(piece) + [None]
    return out


def check_redefinition(units: list[str], concepts: list[tuple[str, str]],
                       this_file: str | None = None) -> list[Finding]:
    """A definitional sentence whose subject is a concept another essay
    introduced. `concepts` is [(name, introduced_in), …]."""
    out = []
    subjects = [(name, where) for name, where in concepts
                if name and where and where != this_file]
    for i, unit in enumerate(units, 1):
        if is_heading(unit):
            continue
        for s in sentences(unit):
            m = _DEFINITION.match(s)
            if not m:
                continue
            term = m.group("term").strip().lower()
            for name, where in subjects:
                if term == name.lower() or term == name.lower() + "s":
                    out.append(Finding(
                        "redefinition", "warning", i, s,
                        f"reads as a definition of '{name}', which "
                        f"{where} introduced — build on it, don't "
                        f"re-introduce it", ref=f"{name} ← {where}"))
    return out


# Italic terms. A borrowed concept is italic on every use (law); a model
# drafting beat by beat sets it italic where it first meets it and drops
# the italics two beats later, and the critic caught that by eye only.
# The check is mechanical: a term the accepted text, the brief, or the
# draft itself has set in italics is flagged wherever the draft then
# writes it in roman. Quotations of a source keep the source's typography
# and footnotes are citations, so both are masked out first, as are the
# italic spans themselves. Emphasis italics ("*is*", "*for*") are the
# false positive to fear: a span that is only function words, or a single
# word under four letters, is not taken as a term. Severity warning: the
# plain English word ("on this occasion") is legitimate prose too.

_ITALIC = re.compile(r"(?<![*\w])\*(?![*\s])([^*\n]+?)(?<![*\s])\*(?![*\w])"
                     r"|(?<![_\w])_(?![_\s])([^_\n]+?)(?<![_\s])_(?![_\w])")
_QUOTED = re.compile(r"“[^”\n]*”|\"[^\"\n]*\"|‘[^‘\n]*?’(?!\w)"
                     r"|(?<!\w)'[^'\n]*?'(?!\w)")
_FOOTNOTE = re.compile(r"\[\^[^\]]*\]|\^\[[^\]]*\]")


def _mask(text: str, pattern: re.Pattern) -> str:
    """`text` with every match of `pattern` blanked to spaces, so match
    positions in the result still index the original."""
    return pattern.sub(lambda m: " " * len(m.group(0)), text)


def _plain_prose(unit: str) -> str:
    """The unit with footnotes and quotations masked, bold markers
    blanked (so `***x***` reads as `*x*` and `**x**` as roman), the
    italics left in place for `_ITALIC` to find."""
    return _mask(_mask(unit.replace("**", "  "), _FOOTNOTE), _QUOTED)


def _is_term(span: str) -> bool:
    from .terms import _OPENERS

    ws = words(span)
    if not ws or len(ws) > 5:
        return False
    if len(ws) == 1 and len(ws[0]) < 4:
        return False
    function = {w.lower() for w in _OPENERS}
    return any(w.lower() not in function for w in ws)


def italic_terms(text: str) -> list[str]:
    """The terms `text` sets in italics, outside quotations and
    footnotes, in order of first appearance, de-duplicated."""
    found: dict[str, None] = {}
    for unit in paragraphs(text or ""):
        if is_heading(unit) or unit.lstrip().startswith("[^"):
            continue
        for m in _ITALIC.finditer(_plain_prose(unit)):
            span = _flat(m.group(1) or m.group(2)).strip(" .,;:!?")
            if _is_term(span):
                found.setdefault(span, None)
    return list(found)


def _term_pattern(term: str) -> re.Pattern:
    """`terms.mention_pattern`, made plural-tolerant from either side: an
    italic "*actual occasions*" must also catch a roman "actual
    occasion", and mention_pattern only adds plurals to the name it is
    given."""
    from .terms import mention_pattern

    forms = [term]
    if term.endswith("ies"):
        forms.append(term[:-3] + "y")
    elif term.endswith("es"):
        forms += [term[:-2], term[:-1]]
    elif term.endswith("s") and not term.endswith("ss"):
        forms.append(term[:-1])
    alternatives = "|".join(f"(?:{mention_pattern(f).pattern})" for f in forms)
    flags = mention_pattern(term).flags
    return re.compile(alternatives, flags)


def _sentence_at(unit: str, start: int, end: int) -> str:
    """The sentence of `unit` around [start, end): from the last
    sentence end before it to the next one after it."""
    ends = [m.end() for m in re.finditer(
        r"[.!?][\"'”’)\]]*(?:\[\^[^\]]*\])?\s+", unit)]
    lo = max([e for e in ends if e <= start], default=0)
    hi = min([e for e in ends if e >= end], default=len(unit))
    return _flat(unit[lo:hi])


def check_italic_terms(units: list[str], accepted: str = "",
                       brief: str = "") -> list[Finding]:
    """A term italic in the accepted text, the brief, or earlier in the
    draft, that the draft later writes in roman. One finding per term
    per unit, at its first roman use there."""
    from .terms import sentence_initial

    origin: dict[str, str] = {}
    for term in italic_terms(accepted):
        origin.setdefault(term.lower(), (term, "in the accepted text"))
    for term in italic_terms(brief):
        origin.setdefault(term.lower(), (term, "in the brief"))
    patterns: dict[str, re.Pattern] = {}
    out = []
    for i, unit in enumerate(units, 1):
        if is_heading(unit) or unit.lstrip().startswith("[^"):
            continue
        prose = _plain_prose(unit)
        italics = []
        for m in _ITALIC.finditer(prose):
            span = _flat(m.group(1) or m.group(2)).strip(" .,;:!?")
            if _is_term(span):
                italics.append((m.start(), span))
        roman = _mask(prose, _ITALIC)
        candidates = dict(origin)
        for _at, span in italics:
            candidates.setdefault(span.lower(),
                                  (span, "earlier in the draft"))
        for key, (term, where) in candidates.items():
            pattern = patterns.setdefault(key, _term_pattern(term))
            for m in pattern.finditer(roman):
                if key not in origin and not any(
                        at < m.start() and span.lower() == key
                        for at, span in italics):
                    continue    # italic only LATER in this unit
                if (" " not in term and term[:1].isupper()
                        and sentence_initial(roman, m.start())):
                    continue    # a capital that is only the sentence's
                quote = _sentence_at(unit, m.start(), m.end())
                out.append(Finding(
                    "italic-term", "warning", i, quote,
                    f"'{term}' is italic {where} but roman here (law: "
                    f"concepts borrowed from other philosophies are italic "
                    f"on every use) — italicize it, unless this is the "
                    f"plain English word", ref=term))
                break
        for _at, span in italics:
            origin.setdefault(span.lower(), (span, "earlier in the draft"))
    return out


# ------------------------------------------------------------ the entry

# The checks that are one style law made mechanical, each with the words
# its law is recognised by. A file whose guide displaces that law (the
# Sermons keep the preacher's "What then have we said?") is not held to
# the check: the law's scope is the check's scope (owner).
LAW_CHECKS = {
    "what-opener": re.compile(r"start sentences? with (?:the word )?\W?what", re.I),
    "this-not-that": re.compile(r"this\W+not\W+that", re.I),
}


LINT_PREFIX = "lint:"        # in a law's `overrides`: the check it displaces


def displaced_checks(layers: list[dict]) -> frozenset[str]:
    """The law-bound checks a file is not held to: `layers` is every law
    that reaches the file (`styles.effective_layers`), and a check is
    dropped when its law reaches the file only displaced, or when a law
    in force names it (`lint:what-opener` in its `overrides`). A book with
    neither keeps the check."""
    out = set()
    for code, pattern in LAW_CHECKS.items():
        laws = [e for e in layers if pattern.search(e.get("statement") or "")]
        if laws and all(e.get("displaced_by") for e in laws):
            out.add(code)
    # A law retired into the lint has no row left to displace, so a law in
    # force names the check itself: `overrides` holds `lint:<code>`.
    for e in layers:
        if e.get("displaced_by"):
            continue
        for part in (e.get("overrides") or "").split(","):
            part = part.strip()
            if part.startswith(LINT_PREFIX) and part[len(LINT_PREFIX):] in LAW_CHECKS:
                out.add(part[len(LINT_PREFIX):])
    return frozenset(out)


def lint_text(text: str, *, corpus: dict[str, list[str]] | None = None,
              concepts: list[tuple[str, str]] | None = None,
              this_file: str | None = None, max_grade: float = 13.0,
              long_sentence: int = 40, overlap_n: int = 8,
              accepted: str = "", brief: str = "",
              skip: frozenset[str] = frozenset()) -> Report:
    """`accepted` and `brief` seed the italic-term check: the writeup's
    accepted text and brief are where a borrowed term is first set in
    italics, and the draft answers for keeping it so. `skip` names checks
    the file is not held to (`displaced_checks`)."""
    units = paragraphs(text)
    findings: list[Finding] = []
    findings += check_what_opener(units)
    findings += check_this_not_that(units)
    findings += check_term_in_definition(units)
    findings += check_em_dashes(units)
    findings += check_sentence_length(units, long_sentence)
    findings += check_reading_grade(units, max_grade)
    if corpus:
        findings += check_overlap(units, corpus, overlap_n)
    if concepts:
        findings += check_redefinition(units, concepts, this_file)
    findings += check_italic_terms(units, accepted, brief)
    findings = [f for f in findings if f.code not in skip]
    findings.sort(key=lambda f: (f.unit, {"error": 0, "warning": 1,
                                          "info": 2}[f.severity], f.code))
    return Report(findings)


def delta(old: Report, new: Report) -> Report:
    """Findings the new text has that the old text did not — what an edit
    INTRODUCED, which is the only thing a replacement is answerable for."""
    seen = {f.key() for f in old.findings}
    return Report([f for f in new.findings if f.key() not in seen])


def corpus_from_files(files: dict[str, str], exclude: str | None = None
                      ) -> dict[str, list[str]]:
    """{file: paragraphs} for overlap checks. `exclude` drops one file —
    the one being edited, whose own text is not "the book already says
    this"."""
    return {name: paragraphs(text) for name, text in sorted(files.items())
            if name != exclude}


def render(report: Report, heading: str = "LINT") -> str:
    """The report as text for a payload or a terminal. Info lines are
    folded to one summary per code so the block stays short."""
    lines = [heading]
    if not report.findings:
        lines.append("(clean)")
        return "\n".join(lines)
    for f in report.findings:
        if f.severity == "info" and f.code != "reading-grade":
            continue
        tag = {"error": "ERROR", "warning": "warn", "info": "info"}[f.severity]
        quote = _flat(f.quote)
        if len(quote) > 160:
            quote = quote[:157] + "…"
        lines.append(f"- [{tag}] ¶{f.unit} {f.code}: {f.message}")
        lines.append(f"    «{quote}»")
    folded = [f for f in report.findings
              if f.severity == "info" and f.code != "reading-grade"]
    if folded:
        counts: dict[str, int] = {}
        for f in folded:
            counts[f.code] = counts.get(f.code, 0) + 1
        lines.append("- [info] " + ", ".join(
            f"{code} ×{n}" for code, n in sorted(counts.items())))
    return "\n".join(lines)


# ------------------------------------------------- the marked view

_TOKEN = re.compile(r"\s+|[^\s]+")


def _tokens(text: str) -> list[str]:
    return _TOKEN.findall(text)


def _strip_bold(text: str) -> str:
    return text.replace("**", "")


def closest_by_ratio(probe, candidates, normalize, floor: float = 0.0,
                     strict: bool = False) -> tuple[int | None, float]:
    """(index, ratio) of the candidate most like `probe` by
    `difflib.SequenceMatcher` ratio, both sides passed through
    `normalize` first (a string or a word list — each caller keeps its
    own). A candidate that normalizes empty is skipped; ties go to the
    first. The index is None when the best ratio is under `floor` (or
    not above it, when `strict`); the ratio is the best one either way.

    The ONE place prose similarity is scored. Autojunk is always off:
    past 200 elements it junks everything seen in more than 1% of the
    sequence — every common letter of a paragraph — and a 260-character
    rewording scored 0.09 against its source (0.74 without), losing to
    short paragraphs with nothing in common (it-9844aefae138)."""
    import difflib

    a = normalize(probe)
    best, best_ratio = None, 0.0
    for k, cand in enumerate(candidates):
        b = normalize(cand)
        if not b:
            continue
        ratio = difflib.SequenceMatcher(None, a, b, autojunk=False).ratio()
        if best is None or ratio > best_ratio:
            best, best_ratio = k, ratio
    if best is None:
        return None, 0.0
    passed = best_ratio > floor if strict else best_ratio >= floor
    return (best if passed else None), best_ratio


def _match_paragraph(unit: str, originals: list[str], floor: float = 0.35
                     ) -> int | None:
    return closest_by_ratio(unit, originals, _normalize_words, floor,
                            strict=True)[0]


def mark_changes(draft: str, original: str) -> str:
    """The draft with every span that differs from the original in bold.

    Each draft paragraph is paired with the original paragraph it most
    resembles (word-sequence similarity above a floor); the words the
    draft adds or changes are wrapped in `**`, unchanged words are left
    plain, and a paragraph with no counterpart is bold whole — new
    material. The draft's own bold markup is removed first, so the marks
    mean one thing. Headings are compared like any other unit.

    Presentation only: nothing here touches the manuscript."""
    import difflib

    originals = [_strip_bold(p) for p in paragraphs(original)]
    out = []
    for unit in paragraphs(draft):
        unit = _strip_bold(unit)
        k = _match_paragraph(unit, originals)
        if k is None:
            out.append(f"**{unit}**")
            continue
        a = _tokens(unit)
        b = _tokens(originals[k])
        a_words = [t.lower().strip(".,;:!?\"'“”‘’()") if not t.isspace() else t
                   for t in a]
        b_words = [t.lower().strip(".,;:!?\"'“”‘’()") if not t.isspace() else t
                   for t in b]
        matcher = difflib.SequenceMatcher(None, a_words, b_words,
                                          autojunk=False)
        pieces: list[tuple[bool, str]] = []
        for op, i1, i2, _j1, _j2 in matcher.get_opcodes():
            chunk = "".join(a[i1:i2])
            if not chunk:
                continue
            pieces.append((op != "equal", chunk))
        # merge runs; whitespace-only changed chunks join their neighbour
        merged: list[tuple[bool, str]] = []
        for changed, chunk in pieces:
            if chunk.isspace() and merged:
                merged[-1] = (merged[-1][0], merged[-1][1] + chunk)
                continue
            if merged and merged[-1][0] == changed:
                merged[-1] = (changed, merged[-1][1] + chunk)
            else:
                merged.append((changed, chunk))
        rendered = []
        for changed, chunk in merged:
            if changed and chunk.strip():
                lead = chunk[:len(chunk) - len(chunk.lstrip())]
                trail = chunk[len(chunk.rstrip()):]
                rendered.append(f"{lead}**{chunk.strip()}**{trail}")
            else:
                rendered.append(chunk)
        out.append("".join(rendered))
    return "\n\n".join(out)


def marked_html(marked: str) -> str:
    """The marked view as an HTML fragment: `**…**` spans become
    `<span class="chg">…</span>`, paragraphs `<p>`, a `#` heading `<h1>`.
    No styling here; the presenting surface supplies the palette."""
    import html as _html

    out = []
    for unit in paragraphs(marked):
        text = unit
        level = 0
        while text.startswith("#"):
            level += 1
            text = text[1:]
        text = text.strip()
        escaped = _html.escape(text)
        parts = escaped.split("**")
        rendered = "".join(
            f'<span class="chg">{part}</span>' if i % 2 else part
            for i, part in enumerate(parts))
        tag = f"h{min(level, 3)}" if level else "p"
        out.append(f"<{tag}>{rendered}</{tag}>")
    return "\n".join(out)


def best_match(unit: str, candidates: list[str]) -> tuple[int | None, float]:
    """(index, ratio) of the candidate paragraph most like `unit` by word
    sequence, or (None, 0.0) when nothing resembles it at all."""
    best, ratio = closest_by_ratio(
        unit, candidates, lambda s: _normalize_words(_strip_bold(s)),
        floor=0.0, strict=True)
    return best, round(ratio, 3)


def changed_only(marked: str) -> tuple[list[str], int]:
    """From a marked view, the paragraphs that carry a change (bold span),
    and the count of unchanged ones left out. Headings are kept only when
    they changed."""
    units = paragraphs(marked)
    kept = [u for u in units if "**" in u]
    return kept, len(units) - len(kept)
