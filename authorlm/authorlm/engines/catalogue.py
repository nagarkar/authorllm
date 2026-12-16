"""The catalogue of read requests: the only road from an engine to the book.

Decided 2026-11-26 (docs/plans/filter-lens-consolidation.md 11.9, U8: owner,
"Yes, one catalogue serving both"): every engine gets manuscript material
only by asking for it by name (Q20), and AuthorLM answers from what is
current (Q20b). One entry per read:

    Request(name, when, params, verb, handler)

- `name`: what the model calls (an OpenAI function name; an MCP tool name
  for claude-headless, engines/mcp_read.py).
- `when`: one line saying when to use it, shown to the model.
- `params`: JSON-schema properties, with `required` naming the mandatory.
- `verb`: the AuthorLM command line that serves it
  (`authorlm engine read <name> --arg k=v`), for the owner to run by hand.
- `handler(reader, args) -> str`: the read itself.

Adding an entry makes it available to every engine at once.

**Reference material** (`reference_list`, `reference_text`): the files
the manuscript's reference.toml names (reference.py), which sit outside
the book. Only those files; anything else is declined.

**Limits.** Only the book is readable: an essay is any file in toc.toml's
reading order (`summaries._context_units`, minus the files the toc never
lists); never drafts, exports, `_retired`, profiles' neighbours or anything
else in the folders. A request outside the book is **declined**, with a
reason the model sees (`Declined`), and logged like any other request.
Read-only: nothing here writes the manuscript, the Doc or the style laws.

**The past** (`essay_version`): a file as it stood at a date, from the
latest `manuscript_versions` snapshot collected at or before it
(`revisions.file_as_of`). The same limit holds, applied to that snapshot:
any file in its own reading order, so a file since split up or removed
(an old recapitulation.md whose sermons now have files of their own) can
be read as it was. When the asked-for file did not exist then, the reply
lists the files that did and the sections whose headings share the
essay's title words, so the model can ask again for the right one.

**Summaries are served as stored inside a turn** (`refresh_in_turns`).
Q20b first had a stale or missing summary rebuilt before it was served;
inside a model turn that made one `essay_summaries` request cost a minute
or more of summary-model calls, serially, and a Recommend over a book with
28 stale essays ran past the 900 s turn limit and was lost (2026-11-26:
108 summary calls, $0.21, no turn recorded). So a turn now gets the stored
summary, marked `[stale]` with a note to check the text, and the summaries
are brought up to date ahead of the turn (the Workflows page's "Bring
summaries up to date", or `authorlm summarize rebuild`). `[engines]
refresh_summaries = true` in authorlm/config.toml (global; default false)
brings the rebuild-on-read back, billed like `summarize rebuild` on the
`[critique]` / `[summaries]` models.

`earlier_instances` reads the workflow package's
`authorlm.workflow.earlier_instances(db, manuscript, essay) -> list|str`
(workflow/history.py): the essay's closed instances, their letters (in
force and superseded), the author's verdicts, edits and discussion. A new
essay not yet in the reading order is served when it has instances.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Callable

DECLINED_PREFIX = "DECLINED: "
REFRESH_KEY = "refresh_summaries"


def refresh_in_turns(config: dict) -> bool:
    """Whether a model turn's `essay_summaries` rebuilds stale summaries
    before serving them: `[engines] refresh_summaries`, default false (the
    module docstring says why)."""
    return bool((config.get("engines") or {}).get(REFRESH_KEY, False))


class Declined(LookupError):
    """A request the catalogue will not serve; the message is the reason
    the model sees."""


@dataclass
class Request:
    name: str
    when: str
    params: dict
    required: tuple[str, ...]
    handler: Callable[["BookReader", dict], str]

    @property
    def verb(self) -> str:
        args = " ".join(f"--arg {p}=<{p}>" for p in self.params)
        return f"authorlm engine read {self.name}" + (f" {args}" if args else "")

    def function_tool(self) -> dict:
        """The OpenAI Responses function definition (strict: every
        property listed in `required`, optional ones nullable)."""
        props = {}
        for key, spec in self.params.items():
            spec = dict(spec)
            if key not in self.required:
                spec["type"] = [spec["type"], "null"]
            props[key] = spec
        return {"type": "function", "name": self.name,
                "description": self.when,
                "parameters": {"type": "object", "properties": props,
                               "required": list(self.params),
                               "additionalProperties": False},
                "strict": True}

    def input_schema(self) -> dict:
        """The plain JSON schema (MCP tool input)."""
        return {"type": "object", "properties": dict(self.params),
                "required": list(self.required),
                "additionalProperties": False}


@dataclass
class BookReader:
    """What a request reads from: one workspace, one manuscript. Opens the
    database on first use. `config` is the project config (for the
    summary refresh); `refresh=False` serves summaries as they stand."""

    workspace: str | None
    manuscript_name: str
    config: dict = field(default_factory=dict)
    refresh: bool = True
    _db: Any = None
    _manuscript: dict | None = None

    @property
    def db(self):
        if self._db is None:
            from .. import api

            self._db = api.open_db(self.workspace)
        return self._db

    @property
    def manuscript(self) -> dict:
        if self._manuscript is None:
            row = self.db.one("SELECT * FROM manuscripts WHERE name = ?",
                              (self.manuscript_name,))
            if not row:
                raise Declined(f"no manuscript named '{self.manuscript_name}'")
            self._manuscript = dict(row)
        return self._manuscript

    def essays(self) -> dict[str, str]:
        """{file: current text} for every essay in the reading order, in
        order. Files the toc never lists are outside the book."""
        from ..summaries import _context_units

        texts, unlisted, _flight = _context_units(self.db, self.manuscript)
        return {f: t for f, t in texts.items() if f not in set(unlisted)}

    def essay(self, file: Any) -> tuple[str, str]:
        if not isinstance(file, str) or not file.strip():
            raise Declined("name the essay's file, e.g. 'good-life.md'")
        file = file.strip()
        essays = self.essays()
        if file not in essays:
            raise Declined(
                f"'{file}' is not an essay in this book's reading order "
                f"(toc.toml); only those can be read. Ask for 'essay_list' "
                f"to see them.")
        return file, essays[file]


# ------------------------------------------------------------ handlers

def _essay_list(reader: BookReader, args: dict) -> str:
    from ..summaries import sections_of

    lines = []
    for n, (file, text) in enumerate(reader.essays().items(), 1):
        secs = sections_of(text)
        title = next((s["heading"] for s in secs if s["heading"]), "")
        lines.append(f"{n}. {file}  {title.lstrip('# ').strip()}"
                     f"  ({len(text.split()):,} words, {len(secs)} sections)")
    return "\n".join(lines) or "The reading order is empty."


def _essay_text(reader: BookReader, args: dict) -> str:
    file, text = reader.essay(args.get("file"))
    return f"ESSAY {file}, as it now stands:\n\n{text}"


def _essay_section(reader: BookReader, args: dict) -> str:
    from ..summaries import sections_of

    file, text = reader.essay(args.get("file"))
    n = args.get("section")
    secs = sections_of(text)
    if not isinstance(n, int) or not 1 <= n <= len(secs):
        raise Declined(f"{file} has sections 1 to {len(secs)}; "
                       f"section {n!r} does not exist")
    sec = secs[n - 1]
    body = "\n\n".join(p["text"] for p in sec["paragraphs"])
    return (f"ESSAY {file}, section {n} of {len(secs)} "
            f"({sec['heading'] or 'preamble'}):\n\n{body}")


def _refresh_summaries(reader: BookReader, file: str, level: str) -> str | None:
    """Bring `file`'s summaries at `level` up to date (Q20b); returns a
    note when it could not, None when they are current."""
    from .. import summaries as sums

    if not reader.refresh:
        return None
    try:
        llms = sums.clients(reader.config)
        if not llms[level].enabled:
            return "the summary model is off ([llm] enabled = false); served as stored"
        if level == "essay":
            state = next((r["state"] for r in sums.status(reader.db, reader.manuscript)
                          if r["file"] == file), "missing")
            if state in ("fresh", "upstream_stale", "rewriting"):
                return None
            sums.rebuild_one(reader.db, reader.manuscript, file, llms,
                             echo=lambda *_a, **_k: None)
        else:
            sums.ensure(reader.db, reader.manuscript, llms, level=level,
                        files=[file], echo=lambda *_a, **_k: None)
    except Exception as err:  # noqa: BLE001 - served as stored, with the reason
        return f"could not refresh ({type(err).__name__}: {err}); served as stored"
    return None


def _essay_summaries(reader: BookReader, args: dict) -> str:
    from .. import summaries as sums

    file, text = reader.essay(args.get("file"))
    level = args.get("level") or "essay"
    if level not in ("essay", "section", "paragraph"):
        raise Declined("level is one of essay, section, paragraph")
    note = _refresh_summaries(reader, file, level)
    got = sums.for_unit(reader.db, reader.manuscript, file, text)
    out = [f"SUMMARIES of {file} (level: {level})"]
    if note:
        out.append(f"NOTE: {note}")
    essay = got.get("essay")
    stale = (essay is None or essay.get("state") not in ("fresh", "upstream_stale")
             or any(s.get("stale") for s in got.get("sections") or [])
             or any(p.get("stale") for p in got.get("paragraphs") or []))
    if stale and not reader.refresh:
        out.append("NOTE: served as stored; marked [stale] or (none) where the "
                   "essay changed since. A finding that rests on such a part "
                   "is checked against essay_text or essay_section.")
    out.append("ESSAY: " + (f"[{essay['state']}] {essay['summary']}" if essay
                            else "(none)"))
    if level in ("section", "paragraph"):
        for s in got.get("sections") or []:
            out.append(f"SECTION {s['n']} ({s['heading'] or 'preamble'}, "
                       f"paragraphs {s['paragraphs'][0]}-{s['paragraphs'][1]})"
                       f"{' [stale]' if s['stale'] else ''}: {s['summary'] or '(none)'}")
    if level == "paragraph":
        for p in got.get("paragraphs") or []:
            out.append(f"P{p['n']} (section {p['section']}, {p['kind']})"
                       f"{' [stale]' if p['stale'] else ''}: {p['gist'] or '(none)'}")
    return "\n".join(out)


def _style_rules(reader: BookReader, args: dict) -> str:
    from ..styles import effective_style

    file, _text = reader.essay(args.get("file"))
    laws = effective_style(reader.db, reader.manuscript["id"], file)
    if not laws:
        return f"No style rules bind {file}."
    lines = [f"STYLE RULES in force for {file} (active only):"]
    for law in laws:
        lines.append(f"- {law['id']} [{law['aspect']}] {law['statement']}")
    return "\n".join(lines)


def _concept_notes(reader: BookReader, args: dict) -> str:
    from .. import concepts as cg

    name = args.get("name")
    mid = reader.manuscript["id"]
    if not name:
        rows = reader.db.all(
            "SELECT name, kind FROM concept_nodes WHERE manuscript_id = ? "
            "AND status NOT IN ('rejected', 'retired') ORDER BY name", (mid,))
        return ("CONCEPTS (name, kind):\n"
                + "\n".join(f"- {r['name']} ({r['kind']})" for r in rows)) \
            if rows else "No concepts on record."
    try:
        shown = cg.show_concept(reader.db, reader.manuscript, str(name))
    except LookupError as err:
        raise Declined(str(err))
    node = shown["node"]
    if node.get("status") in ("rejected", "retired"):
        raise Declined(f"'{name}' is {node['status']}; only current concepts are served")
    lines = [f"CONCEPT {node['name']} ({node.get('kind')})",
             f"notes: {node.get('notes') or '(none)'}"]
    aliases = cg.node_aliases(node)
    if aliases:
        lines.append("aliases: " + ", ".join(aliases))
    for e in shown["edges"]:
        lines.append(f"- {e['from_name']} {e['relation']} {e['to_name']}")
    return "\n".join(lines)


def _profile(reader: BookReader, args: dict) -> str:
    from .. import api

    key = args.get("key")
    if key and ("/" in str(key) or "\\" in str(key) or str(key).startswith(".")):
        raise Declined("a profile key is a plain name, e.g. 'audience'")
    try:
        got = api.get_profile(reader.manuscript, key or None)
    except LookupError as err:
        raise Declined(str(err))
    if "profiles" in got:
        return ("PROFILES (key, words):\n"
                + "\n".join(f"- {p['key']} ({p['words']} words)" for p in got["profiles"])) \
            if got["profiles"] else "No profiles on record."
    return f"PROFILE {got['key']}:\n\n{got['content']}"


def _essay_version(reader: BookReader, args: dict) -> str:
    """A file as it stood at a past date (`revisions.file_as_of`): its
    text, or one numbered section of it; when the file did not exist
    then, the files that did and the headings that match its title."""
    from ..revisions import file_as_of
    from ..summaries import sections_of

    file, as_of = args.get("file"), args.get("as_of")
    if not isinstance(file, str) or not file.strip():
        raise Declined("name the file, e.g. 'good-life.md'")
    if not isinstance(as_of, str) or not as_of.strip():
        raise Declined("give as_of, a date such as '2026-10-10' or "
                       "'2026-10-10T14:30'")
    current = reader.essays().get(file.strip())
    try:
        got = file_as_of(reader.db, reader.manuscript, file, as_of,
                         current_text=current)
    except (LookupError, ValueError) as err:
        raise Declined(str(err))
    head = (f"snapshot v{got['version_no']}, collected {got['created_at']} "
            f"(the latest at or before {as_of})")
    if got["file"] is None:
        out = [f"FILE {got['requested']} did not exist in {head}.",
               "Files in that snapshot's reading order: "
               + (", ".join(got["book"]) or "(none)") + "."]
        if got["matches"]:
            out.append("Sections of that snapshot whose headings share this "
                       f"essay's title words ({', '.join(got['title_words'])}); "
                       "ask for one with essay_version(file, as_of, section):")
            out += [f"- {m['file']} section {m['section']}: {m['heading']}"
                    for m in got["matches"]]
        else:
            out.append("No heading in that snapshot shares this essay's title "
                       "words; ask for one of the files above.")
        return "\n".join(out)
    text = got["text"]
    named = (f"{got['file']} (now {got['requested']})"
             if got["file"] != got["requested"] else got["file"])
    if current is None:
        status = "it is not an essay of the book now"
    elif current == text:
        status = "unchanged since: the same as the current text"
    else:
        status = "it has changed since"
    section = args.get("section")
    if section is not None:
        secs = sections_of(text)
        if not isinstance(section, int) or not 1 <= section <= len(secs):
            raise Declined(f"{got['file']} had sections 1 to {len(secs)} in "
                           f"v{got['version_no']}; section {section!r} did not exist")
        sec = secs[section - 1]
        body = "\n\n".join(p["text"] for p in sec["paragraphs"])
        return (f"FILE {named}, section {section} of {len(secs)} "
                f"({sec['heading'] or 'preamble'}), as of {head}; {status}:"
                f"\n\n{body}")
    return f"FILE {named} as of {head}; {status}:\n\n{text}"


def _earlier_instances(reader: BookReader, args: dict) -> str:
    from .. import workflow
    from ..workflow import core as wcore

    try:
        file, _text = reader.essay(args.get("file"))
    except Declined:
        # A new essay's workflow names a file the toc does not list yet.
        file = str(args.get("file") or "").strip()
        if not file or "/" in file or "\\" in file or file.startswith(".") \
                or not wcore.instances(reader.db, reader.manuscript, file):
            raise
    got = workflow.earlier_instances(reader.db, reader.manuscript, file)
    if isinstance(got, str):
        return got
    return json.dumps(got, ensure_ascii=False, indent=1, default=str)


def _reference_list(reader: BookReader, args: dict) -> str:
    from .. import reference

    ref = reference.load(reader.manuscript)
    if not ref.files:
        return "This manuscript names no reference material."
    lines = ["The manuscript's reference material (name, size). Reference "
             "is read to stay consistent with; it is never text to edit."]
    lines += [f"- {f.name} ({f.chars:,} characters)" for f in ref.files]
    return "\n".join(lines)


def _reference_text(reader: BookReader, args: dict) -> str:
    from .. import reference

    name = args.get("name")
    if not isinstance(name, str) or not name.strip():
        raise Declined("name the reference file; 'reference_list' lists them")
    found = reference.load(reader.manuscript).by_name(name.strip())
    if found is None:
        raise Declined(f"'{name}' is not in this manuscript's reference "
                       "material (reference.toml); only those files can be "
                       "read. Ask for 'reference_list' to see them.")
    return found.text()


_FILE = {"file": {"type": "string",
                  "description": "the essay's file name as the reading order lists it"}}

CATALOGUE: tuple[Request, ...] = (
    Request("essay_list",
            "The book's essays in reading order (file, title, size). Use it "
            "to find an essay's file name before asking for it.",
            {}, (), _essay_list),
    Request("essay_text",
            "The whole current text of one essay in the book. Use it when a "
            "finding rests on what another essay says (check it against the "
            "text, not only its summary).",
            dict(_FILE), ("file",), _essay_text),
    Request("essay_section",
            "One section (the text under one subheading, numbered from 1) of "
            "an essay in the book.",
            {**_FILE, "section": {"type": "integer",
                                  "description": "section number, from 1"}},
            ("file", "section"), _essay_section),
    Request("essay_summaries",
            "An essay's summaries as stored (a part the essay changed since is "
            "marked [stale]): the essay summary, or with level 'section' or "
            "'paragraph' the finer ones too. Use it to decide whether a whole "
            "essay is worth reading.",
            {**_FILE, "level": {"type": "string",
                                "enum": ["essay", "section", "paragraph"],
                                "description": "default essay"}},
            ("file",), _essay_summaries),
    Request("style_rules",
            "The style rules in force for an essay (active only), with their ids.",
            dict(_FILE), ("file",), _style_rules),
    Request("concept_notes",
            "A concept's notes, aliases and relations; without a name, the list "
            "of current concepts.",
            {"name": {"type": "string", "description": "the concept's name"}},
            (), _concept_notes),
    Request("profile",
            "A manuscript profile (declared context about the book: audience, "
            "market, scheme, ...); without a key, the list of profiles.",
            {"key": {"type": "string", "description": "profile key, e.g. 'audience'"}},
            (), _profile),
    Request("essay_version",
            "A file of the book as it stood at a past date or time: the "
            "latest snapshot collected at or before as_of. Use it whenever "
            "the brief or the author points to an earlier version (\"the "
            "version of 10 October\", \"what it said last month\"). If the "
            "file did not exist then, the reply lists the files that did "
            "and the sections whose headings match the essay's title; ask "
            "again with that file and section. Any file in that snapshot's "
            "reading order can be asked for, including one since split up "
            "or removed.",
            {"file": {"type": "string",
                      "description": "the file name, as the reading order "
                                     "lists it now or listed it then"},
             "as_of":{"type": "string",
                       "description": "YYYY-MM-DD (the whole day) or "
                                      "YYYY-MM-DDTHH:MM, the author's local "
                                      "time unless it ends in Z"},
             "section": {"type": "integer",
                         "description": "only this section of the old file, "
                                        "numbered from 1"}},
            ("file", "as_of"), _essay_version),
    Request("earlier_instances",
            "This essay's earlier workflow instances: their findings, the "
            "author's decisions and the discussion. Context to weigh, never "
            "binding.",
            dict(_FILE), ("file",), _earlier_instances),
    Request("reference_list",
            "The manuscript's reference material, by name and size: files "
            "outside the book that it must stay consistent with (its "
            "reference.toml).",
            {}, (), _reference_list),
    Request("reference_text",
            "The whole text of one file of the manuscript's reference "
            "material. Use it before you answer from a reference file you "
            "were not given whole.",
            {"name": {"type": "string",
                      "description": "the file's name as reference_list gives it"}},
            ("name",), _reference_text),
)

BY_NAME = {r.name: r for r in CATALOGUE}


def listing() -> str:
    """The catalogue as lines for a prompt: name(params): when."""
    lines = []
    for r in CATALOGUE:
        params = ", ".join(p + ("" if p in r.required else "?") for p in r.params)
        lines.append(f"- {r.name}({params}): {r.when}")
    return "\n".join(lines)


def run(reader: BookReader, name: str, args: dict | None) -> tuple[str, dict]:
    """Serve one request. Returns (the text the model gets, the log entry
    {name, args, chars, declined}). Never raises for a bad request: an
    unknown name, a bad argument or anything outside the book comes back
    as `DECLINED: <reason>`, which the model sees."""
    args = {k: v for k, v in (args or {}).items() if v is not None}
    declined = None
    try:
        request = BY_NAME.get(name)
        if request is None:
            raise Declined(f"there is no read request named '{name}'; "
                           f"the catalogue has {', '.join(BY_NAME)}")
        unknown = sorted(set(args) - set(request.params))
        if unknown:
            raise Declined(f"{name} takes no {', '.join(unknown)}")
        lacking = [p for p in request.required if p not in args]
        if lacking:
            raise Declined(f"{name} needs {', '.join(lacking)}")
        text = request.handler(reader, args)
    except Declined as err:
        declined = str(err)
        text = DECLINED_PREFIX + declined
    return text, {"name": name, "args": args, "chars": len(text),
                  "declined": declined}
