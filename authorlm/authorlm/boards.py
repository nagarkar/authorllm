"""Merge boards: one essay's current text beside up to two past versions
of it, paragraph by paragraph, coloured by the topics they share.

The owner merges material from older versions of an essay into today's
text. A board sets the versions side by side so that is easy to see:

- **green**: the paragraph carries a topic that also appears in another
  version of the board;
- **blue**: its topics appear only in this version (new or dropped);
- **plain**: unclassified (headings, image and editing tags, scraps).

A board is made from a manuscript, an essay (a file the table of contents
lists) and one or two past days. Each past text comes from version
history (`revisions.file_as_of`, which follows renames); the current text
is read from disk. All of them are frozen into the board when it is made;
a later text needs a new board.

**Paragraph ids** (owner): a paragraph is named by its version's key and
a hash of its text (`para_id`), never by its place, so a done mark or a
topic stays on the paragraph it was given to wherever that paragraph
stands, and a paragraph whose words changed is a new paragraph. The
model is shown short place labels (`ref`, like a.12), which cost fewer
tokens and are hard to mistype; `check_reply` turns them back into ids.

**Topic matching** (`run_match`) is one billed model call: every version's
numbered paragraphs go to the model with `MATCH_SYSTEM` (from the brief
the prototype's matching agents worked to), and the reply
`{topics:[{id,label}], paras:{para id:[topic ids]}}` is stored on the
board. `estimate` gives the spend before the run; the page shows it, and
a run over the `[usage] expensive_usd` line (0.50 by default) needs the
owner's second tap. The page starts the run as a background thread
(`start_match`): the request returns at once and the page polls the
board's `match_state` (running, done, failed). A run left `running` by a
server that is gone is read as failed, "interrupted".

Model: `[boards] model` in config.toml, default `DEFAULT_MODEL`;
`[boards] effort` (default "low": an approximate match needs little
thinking, and a long essay at "medium" ran past 32,000 tokens) and `max_tokens` (default 32000).

Done marks (`board_marks`) are one row per ticked paragraph, kept in the
workspace database so they follow the owner between phone and desktop.

`dispatch` is the page's transport (`/api/boards` on the audiobook
server), as `forms_page.dispatch` is Merge forms'.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import unicodedata
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from .db import Database, ko_fields, loads, now_iso

METHODS = ("essays", "history", "resolve", "list", "create", "get", "match",
           "mark", "remove")
DEFAULT_MODEL = "anthropic/claude-sonnet-5"
DEFAULT_EFFORT = "low"
DEFAULT_MAX_TOKENS = 32000
DEFAULT_LINE_USD = 0.50
PAST_KEYS = ("a", "b")
CURRENT_KEY = "t"

OWNER = f"{os.getpid()}:{uuid.uuid4().hex[:8]}"
_LIVE: dict[str, threading.Thread] = {}
_LOCK = threading.Lock()

_NOTE = re.compile(r"^\[\^[^\]]+\]:")
_TAG = re.compile(r"^(!\[|\[(Omit|Only|Illustration|Image|Caption)\b|<)")


# ------------------------------------------------------------ paragraphs

def normalize(block: str) -> str:
    """A block's text as its id reads it: Unicode NFC, every run of
    white space one space, no space at either end. A rewrapped line or a
    trailing space is the same paragraph; any other change is not."""
    return re.sub(r"\s+", " ", unicodedata.normalize("NFC", block)).strip()


def para_id(key: str, block: str, seen: dict[str, int]) -> str:
    """`<key>:<first 10 hex of sha1 of the normalized text>`. The second
    and later blocks of one version with the same text (a repeated "* * *"
    say) get `:2`, `:3`… in reading order; `seen` counts them."""
    base = f"{key}:{hashlib.sha1(normalize(block).encode('utf-8')).hexdigest()[:10]}"
    seen[base] = seen.get(base, 0) + 1
    return base if seen[base] == 1 else f"{base}:{seen[base]}"


def segment(text: str, key: str) -> list[dict]:
    """A version's text as blocks, split on blank lines:
    `{id, ref, head: True, x}` for a one-line heading, else
    `{id, ref, k, h, x}` with kind `k` p (paragraph), note (a footnote
    body) or tag (an image, illustration or editing tag) and `h` the
    heading it sits under. `id` is `para_id`; `ref` is the block's place,
    "<key>.<n>", for the model only."""
    out: list[dict] = []
    heading = ""
    n = 0
    seen: dict[str, int] = {}
    for block in re.split(r"\n\s*\n", text or ""):
        block = block.strip()
        if not block:
            continue
        if block.startswith("#") and "\n" not in block:
            heading = re.sub(r"[*_#]", "", block).strip()
            out.append({"id": para_id(key, block, seen), "ref": f"{key}.{n}",
                        "head": True, "x": block})
        else:
            kind = ("note" if _NOTE.match(block)
                    else "tag" if _TAG.match(block) else "p")
            out.append({"id": para_id(key, block, seen), "ref": f"{key}.{n}",
                        "k": kind, "h": heading, "x": block})
        n += 1
    return out


def match_input(versions: list[dict]) -> str:
    """The text the matching model reads: every version's blocks in
    reading order, each with its place label in brackets; headings shown but not
    to be classified, notes and tags marked."""
    lines: list[str] = []
    for v in versions:
        # Today's column is named "today", not by its date, so the same
        # texts make the same request (and replay its recording) any day.
        name = "today" if v["key"] == CURRENT_KEY else v["label"]
        lines.append(f"\n===== VERSION {name} ({v['key']}) =====\n")
        for p in segment(v["text"], v["key"]):
            if p.get("head"):
                plain = re.sub(r"[*_#]", "", p["x"]).strip()
                lines.append(f"\n## {plain}   [{p['ref']}]\n")
            elif p["k"] == "p":
                lines.append(f"[{p['ref']}] {p['x']}\n")
            else:
                lines.append(f"[{p['ref']}] ({p['k']}) {p['x'][:200]}\n")
    return "\n".join(lines)


MATCH_SYSTEM = """\
You are a careful editor of a philosophy book. The author is merging \
older versions of one essay into today's text. They want a colour-coded \
view: paragraphs that cover the same subject in more than one version \
(green), paragraphs whose subject appears only in that one version \
(blue), and paragraphs that are neither (plain). Your job is the \
matching. You change no text.

INPUT. Every version's paragraphs in reading order. Each paragraph \
starts with its id in brackets, like [a.12]; the letter before the dot \
names the version (its header line says which). Headings are shown as \
"## Heading [id]": do not classify headings. Some paragraphs are marked \
(note) (a footnote) or (tag) (an image, illustration or editing tag).

OUTPUT. One compact JSON object on as few lines as you like, nothing \
else:
{"topics": [{"id": "T1", "label": "The burning house: choosing whom to save", \
"paras": ["a.3", "b.2", "t.7"]}, ...],
 "none": ["a.9", "t.12"]}

- Every non-heading paragraph id appears exactly once: under the topic \
it is mainly about, or in "none". A paragraph that plainly covers two \
subjects may appear under a second topic as well.
- A topic is a subject or subtopic: roughly what one paragraph or a \
short run of paragraphs is about ("Epictetus's lamp", "why a rule is a \
hypothesis"). Not a whole essay's theme, and not a single sentence. \
Label it in plain words, at most about 10 words, so the author \
recognises it at a glance.
- The match is approximate, on purpose. Two paragraphs share a topic \
when they are about roughly the same subject or subtopic, even if the \
wording, argument or examples differ a lot. Do not require the same \
claim. Do not split hairs.
- Footnotes get the topic of what they annotate, or a topic \
of their own if they carry new material.
- Every paragraph marked (tag) goes in "none". Otherwise put in \
"none" only paragraphs with no subject to match: one-line scraps, \
captions and the like.
- A topic that appears in only one version is fine: that is exactly \
what the author needs to see (new in that version). Do not stretch a \
match to avoid it.
- A topic's paragraphs come from any versions; that is the whole \
point. Think briefly: the match is approximate.
"""


def colour(versions: list[dict], topics: dict) -> dict:
    """The board's paragraphs with their colours, from the stored topic
    match. Returns {topics: {id: label}, versions: [{key, label, paras}],
    missing: [ids the match left out]}; each non-heading paragraph gets
    `tp` (its topic ids), `in` (the other version keys that carry one of
    them, in board order) and `c`: g (shared), b (only here), n
    (unclassified). Before any match every paragraph is n."""
    order = [v["key"] for v in versions]
    labels = {t["id"]: t["label"] for t in topics.get("topics", [])
              if isinstance(t, dict) and "id" in t and "label" in t}
    given = topics.get("paras") or {}
    matched = bool(given)
    split = {v["key"]: segment(v["text"], v["key"]) for v in versions}
    where: dict[str, set[str]] = {}
    missing: list[str] = []
    for key, paras in split.items():
        for p in paras:
            if p.get("head"):
                continue
            tp = given.get(p["id"])
            if tp is None:
                tp = []
                if matched:
                    missing.append(p["id"])
            p["tp"] = [t for t in tp if t in labels]
            for t in p["tp"]:
                where.setdefault(t, set()).add(key)
    for key, paras in split.items():
        for p in paras:
            if p.get("head"):
                continue
            others = sorted(set().union(*(where[t] for t in p["tp"])) - {key},
                            key=order.index) if p["tp"] else []
            p["in"] = others
            p["c"] = "n" if not p["tp"] else ("g" if others else "b")
    return {"topics": labels,
            "versions": [{"key": v["key"], "label": v["label"],
                          "paras": split[v["key"]]} for v in versions],
            "missing": missing}


def check_reply(reply: Any, versions: list[dict]) -> dict:
    """The model's reply as a stored match: topics with ids and labels,
    and paras keyed by paragraph id (`para_id`), from the place labels the
    model was shown, limited to the board's own non-heading paragraphs.
    ValueError when it is not the shape asked for."""
    if not isinstance(reply, dict) or not isinstance(reply.get("topics"), list):
        raise ValueError("the model's reply was not {topics, none}")
    if not isinstance(reply.get("paras"), dict):
        # The asked-for shape: each topic lists its paragraphs, "none" the
        # unclassified. Stored as paras: {id: [topic ids]}.
        paras_of: dict[str, list] = {pid: [] for pid in reply.get("none") or []
                                     if isinstance(pid, str)}
        for t in reply["topics"]:
            if isinstance(t, dict) and isinstance(t.get("paras"), list):
                for pid in t["paras"]:
                    if isinstance(pid, str):
                        paras_of.setdefault(pid, []).append(t.get("id"))
        reply = {**reply, "paras": paras_of}
    topics = [{"id": str(t["id"]), "label": str(t["label"])}
              for t in reply["topics"]
              if isinstance(t, dict) and t.get("id") and t.get("label")]
    known = {t["id"] for t in topics}
    by_ref = {p["ref"]: p for v in versions for p in segment(v["text"], v["key"])
              if not p.get("head")}
    # A tag (an image, an illustration, an editing tag) is never matched,
    # whatever the model said: it has no subject of its own to merge.
    paras = {by_ref[ref]["id"]: ([] if by_ref[ref]["k"] == "tag"
                                 else list(dict.fromkeys(str(t) for t in tp
                                                         if str(t) in known)))
             for ref, tp in reply["paras"].items()
             if ref in by_ref and isinstance(tp, list)}
    used = {t for tp in paras.values() for t in tp}
    topics = [t for t in topics if t["id"] in used]
    return {"topics": topics, "paras": paras}


def place_to_text_ids(versions: list[dict]) -> dict[str, str]:
    """Each block's place label (`ref`, the id boards stored before ids
    were made from the text) to its `para_id`; for the one-time move in
    `Database._migrate_board_para_ids`."""
    return {p["ref"]: p["id"] for v in versions
            for p in segment(v.get("text") or "", v["key"])}


# ------------------------------------------------------------ the essay

def _root(manuscript: dict) -> Path:
    return Path(manuscript["path"])


def _toc_text(manuscript: dict) -> str:
    from .structure import TOC_FILENAME

    path = _root(manuscript) / TOC_FILENAME
    return path.read_text(encoding="utf-8") if path.is_file() else ""


def current_text(manuscript: dict, file: str) -> str:
    path = _root(manuscript) / file
    if not path.is_file():
        raise LookupError(f"{file} is not in {manuscript['name']}'s folder")
    return path.read_text(encoding="utf-8")


def essays(manuscript: dict) -> list[dict]:
    """The files the table of contents lists, in reading order, each with
    its title (the toc's tab title, else the file's first heading)."""
    from .structure import parse_toc_tree, tab_titles, title_of

    toc = _toc_text(manuscript)
    titles = tab_titles(toc)
    out = []
    for name, depth in parse_toc_tree(toc):
        path = _root(manuscript) / name
        if not path.is_file():
            continue
        title = titles.get(name) or title_of(path.read_text(encoding="utf-8")) or name
        out.append({"file": name, "title": title, "depth": depth})
    return out


def _local_day(stamp: str) -> str:
    """A stored UTC stamp as this machine's local date, YYYY-MM-DD."""
    try:
        moment = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return (stamp or "")[:10]
    return moment.astimezone().date().isoformat()


def _words(text: str | None) -> int:
    return len((text or "").split())


def history(db: Database, manuscript: dict, file: str) -> list[dict]:
    """The days the essay's text changed, newest first: for each, the
    last text recorded that day (what `resolve` gives for the day), its
    version number and word count. Days whose text equals today's are
    marked `same_as_now`. Follows the essay's earlier names."""
    from . import docs, revisions

    by_no = {v["version_no"]: v for v in revisions.list_versions(db, manuscript["id"])}
    seen: dict[int, str] = {}
    for name in docs.names_of(db, manuscript["id"], file):
        for no, digest in revisions.file_history(db, manuscript["id"], name):
            seen.setdefault(no, digest)
    try:
        now_hash = revisions.text_hash(current_text(manuscript, file))
    except LookupError:
        now_hash = ""
    # The last text of each day (what `resolve` gives for that day), then
    # only the days whose text differs from the day before it.
    last_of_day: dict[str, tuple[int, str, str]] = {}
    for no in sorted(seen):
        version = by_no.get(no)
        if version:
            last_of_day[_local_day(version["created_at"])] = (
                no, version["created_at"], seen[no])
    out = []
    previous = None
    for day in sorted(last_of_day):
        no, recorded_at, digest = last_of_day[day]
        if digest == previous:
            continue
        previous = digest
        out.append({"as_of": day, "version_no": no, "recorded_at": recorded_at,
                    "words": _words(revisions.text_of(db, digest)),
                    "same_as_now": digest == now_hash})
    return list(reversed(out))


def resolve(db: Database, manuscript: dict, file: str, as_of: str,
            past_file: str | None = None) -> dict:
    """The essay as it stood on `as_of` (a day, YYYY-MM-DD): {found, file,
    version_no, recorded_at, words, text} when the version holds it (under
    `past_file` when given, else any name the essay carried). Otherwise
    found is False and `book` lists that version's files, `matches` the
    headings where the essay most likely stood."""
    from . import revisions

    try:
        now = current_text(manuscript, file)
    except LookupError:
        now = None
    past = revisions.file_as_of(db, manuscript, past_file or file, as_of,
                                current_text=now)
    out = {"as_of": as_of, "version_no": past["version_no"],
           "recorded_at": past["created_at"], "found": past["file"] is not None,
           "file": past["file"], "words": _words(past["text"]),
           "text": past["text"]}
    if not out["found"]:
        out.update(book=past["book"], matches=past["matches"])
    return out


def _day_label(day: str) -> str:
    try:
        d = datetime.fromisoformat(day).date()
    except ValueError:
        return day
    return f"{d.day} {d.strftime('%b')} {d.year}"


# ------------------------------------------------------------ storage

def create(db: Database, manuscript: dict, file: str,
           pasts: list[dict]) -> dict:
    """A new board for `file` against one or two past days
    (`[{as_of, file?}]`). Freezes every text into the board."""
    pasts = [p for p in pasts if p and p.get("as_of")]
    if not 1 <= len(pasts) <= 2:
        raise ValueError("pick one or two past versions to compare")
    listed = {e["file"]: e["title"] for e in essays(manuscript)}
    if file not in listed:
        raise LookupError(f"{file} is not in {manuscript['name']}'s table of contents")
    versions = []
    for p in pasts:
        got = resolve(db, manuscript, file, str(p["as_of"]), p.get("file") or None)
        if not got["found"]:
            raise LookupError(f"{file} is not in the version of {p['as_of']}; "
                              f"pick the file it was in then")
        versions.append({"label": _day_label(got["as_of"]), "as_of": got["as_of"],
                         "file": got["file"], "version_no": got["version_no"],
                         "recorded_at": got["recorded_at"], "text": got["text"]})
    versions.sort(key=lambda v: (v["recorded_at"], v["as_of"]))
    for key, v in zip(PAST_KEYS, versions):
        v["key"] = key
    today = datetime.now().astimezone().date().isoformat()
    versions.append({"key": CURRENT_KEY, "label": f"Current ({_day_label(today)})",
                     "as_of": today, "file": file, "version_no": None,
                     "recorded_at": now_iso(),
                     "text": current_text(manuscript, file)})
    row = {**ko_fields("brd"), "manuscript_id": manuscript["id"], "file": file,
           "title": listed[file], "versions": json.dumps(versions, ensure_ascii=False)}
    db.insert("boards", row)
    return {"id": row["id"]}


def _board(db: Database, manuscript: dict, board_id: str) -> dict:
    row = db.one("SELECT * FROM boards WHERE id = ? AND manuscript_id = ? "
                 "AND removed_at IS NULL", (board_id, manuscript["id"]))
    if not row:
        raise LookupError(f"no board {board_id} in {manuscript['name']}")
    row = dict(row)
    _reap(db, row)
    return row


def _reap(db: Database, row: dict) -> None:
    """A run left `running` by a server that is gone is failed."""
    if row["match_state"] != "running":
        return
    owner = row["match_owner"] or ""
    if owner == OWNER:
        if row["id"] in _LIVE:
            return
    else:
        try:
            os.kill(int(owner.split(":", 1)[0]), 0)
            return
        except PermissionError:
            return
        except (ProcessLookupError, ValueError):
            pass
    error = "interrupted: the server stopped during the run; nothing was stored"
    db.update("boards", row["id"], {"match_state": "failed", "match_error": error})
    row.update(match_state="failed", match_error=error)


def done_ids(db: Database, board_id: str) -> list[str]:
    return [r["para_id"] for r in db.all(
        "SELECT para_id FROM board_marks WHERE board_id = ? AND done = 1",
        (board_id,))]


def mark(db: Database, manuscript: dict, board_id: str, para_id: str,
         done: bool) -> dict:
    board = _board(db, manuscript, board_id)
    ids = {p["id"] for v in loads(board["versions"], [])
           for p in segment(v["text"], v["key"])}
    if para_id not in ids:
        raise LookupError(f"no paragraph {para_id} on this board")
    at = now_iso()
    row = db.one("SELECT id FROM board_marks WHERE board_id = ? AND para_id = ?",
                 (board_id, para_id))
    if row:
        db.update("board_marks", row["id"], {"done": int(bool(done)), "updated_at": at})
    else:
        db.insert("board_marks", {**ko_fields("bmk"), "board_id": board_id,
                                  "para_id": para_id, "done": int(bool(done)),
                                  "updated_at": at})
    return {"done": done_ids(db, board_id)}


def remove(db: Database, manuscript: dict, board_id: str) -> dict:
    _board(db, manuscript, board_id)
    db.update("boards", board_id, {"removed_at": now_iso()})
    return {"removed": board_id}


def _counts(versions: list[dict], topics: dict, done: set[str]) -> dict:
    """Paragraphs to handle (coloured ones; before a match, every one
    but tags) and how many are ticked."""
    view = colour(versions, topics)
    matched = bool(topics.get("paras"))
    total = handled = 0
    for v in view["versions"]:
        for p in v["paras"]:
            if not p.get("head") and (p["c"] != "n" if matched else p["k"] != "tag"):
                total += 1
                handled += p["id"] in done
    return {"total": total, "handled": handled}


def list_boards(db: Database, manuscript: dict) -> list[dict]:
    out = []
    for row in db.all("SELECT * FROM boards WHERE manuscript_id = ? AND "
                      "removed_at IS NULL ORDER BY created_at DESC",
                      (manuscript["id"],)):
        row = dict(row)
        _reap(db, row)
        versions = loads(row["versions"], [])
        topics = loads(row["topics"], {})
        out.append({"id": row["id"], "file": row["file"], "title": row["title"],
                    "created_at": row["created_at"],
                    "versions": [v["label"] for v in versions],
                    "state": row["match_state"],
                    "topics": len(topics.get("topics", [])),
                    **_counts(versions, topics, set(done_ids(db, row["id"])))})
    return out


# ------------------------------------------------------------ the model

def settings(config: dict) -> dict:
    boards = config.get("boards", {}) or {}
    usage_cfg = config.get("usage", {}) or {}
    return {"model": (boards.get("model") or DEFAULT_MODEL).strip(),
            "effort": boards.get("effort", DEFAULT_EFFORT),
            "max_tokens": int(boards.get("max_tokens", DEFAULT_MAX_TOKENS)),
            "line_usd": float(usage_cfg.get("expensive_usd", DEFAULT_LINE_USD))}


def estimate(versions: list[dict], config: dict) -> dict:
    """The run's expected spend before it is sent: input at four
    characters a token; output at 60 tokens a paragraph (the reply and
    the model's thinking: a 414-paragraph board used 26,000) plus 4,000.
    From llmlm's prices."""
    from . import usage

    s = settings(config)
    paras = sum(1 for v in versions for p in segment(v["text"], v["key"])
                if not p.get("head"))
    tokens_in = (len(MATCH_SYSTEM) + len(match_input(versions))) // 4
    tokens_out = 60 * paras + 4000
    usd = usage.estimate(s["model"], tokens_in, tokens_out, 0, 0)
    return {"model": s["model"], "paragraphs": paras, "input_tokens": tokens_in,
            "output_tokens": tokens_out,
            "usd": round(usd, 2) if usd is not None else None,
            "line_usd": s["line_usd"],
            "over_line": usd is None or usd > s["line_usd"]}


def _client(config: dict):
    from .llm import LLMClient

    s = settings(config)
    client = LLMClient(config)
    client.model = s["model"]
    client.purpose = "boards"
    client.timeout = 600
    client.max_tokens = s["max_tokens"]
    client.effort = s["effort"]
    return client


def run_match(db: Database, manuscript: dict, board_id: str, config: dict) -> dict:
    """Send the board to the model and store the topic match. Raises on a
    failed call or a reply of the wrong shape; the board keeps its last
    good match then."""
    from . import usage
    from .llm import _parse_json_reply

    board = dict(db.one("SELECT * FROM boards WHERE id = ?", (board_id,)))
    versions = loads(board["versions"], [])
    client = _client(config)
    reply = client.draft([MATCH_SYSTEM + "\nReply with the JSON object only."],
                         [match_input(versions)])
    parsed = _parse_json_reply(reply.text)
    stored = check_reply(parsed, versions)
    spent = usage.estimate(client.model, client.input_tokens, client.output_tokens,
                           client.cache_read_tokens, client.cache_write_tokens)
    db.update("boards", board_id, {
        "topics": json.dumps(stored, ensure_ascii=False), "match_state": "done",
        "match_error": "", "matched_at": now_iso(), "model": client.model,
        "cost_usd": round(spent, 4) if spent is not None else None})
    view = colour(versions, stored)
    return {"topics": len(stored["topics"]), "missing": view["missing"],
            "cost_usd": spent}


def start_match(workspace: str | None, manuscript: dict, board_id: str,
                config: dict, confirm: bool = False,
                opener: Callable[[str | None], Database] | None = None) -> dict:
    """Start `run_match` on its own thread and return at once. A run over
    the spend line needs `confirm`; a board already running is left alone."""
    from . import api

    open_db = opener or api.open_db
    db = open_db(workspace)
    board = _board(db, manuscript, board_id)
    if board["match_state"] == "running":
        return {"state": "running"}
    cost = estimate(loads(board["versions"], []), config)
    if cost["over_line"] and not confirm:
        return {"state": "", "needs_confirm": True, "estimate": cost}
    def work() -> None:
        own = open_db(workspace)
        try:
            run_match(own, manuscript, board_id, config)
        except Exception as err:  # noqa: BLE001 — recorded on the board
            own.update("boards", board_id, {
                "match_state": "failed",
                "match_error": f"{type(err).__name__}: {err}"[:600]})
        finally:
            with _LOCK:
                if _LIVE.get(board_id) is thread:
                    _LIVE.pop(board_id, None)

    thread = threading.Thread(target=work, name=f"board-match-{board_id}", daemon=True)
    # One run per board, whatever the taps: the claim is one conditional
    # UPDATE, so of two requests at once only the first changes the row.
    # The thread is registered under the lock before the claim, so a read
    # in between never takes the run for an orphan.
    with _LOCK:
        if board_id in _LIVE:
            return {"state": "running"}
        _LIVE[board_id] = thread
        claimed = db.conn.execute(
            "UPDATE boards SET match_state = 'running', match_error = '', "
            "match_owner = ?, match_started_at = ?, version = version + 1 "
            "WHERE id = ? AND match_state != 'running'",
            (OWNER, now_iso(), board_id)).rowcount
        db.conn.commit()
        if not claimed:
            _LIVE.pop(board_id, None)
            return {"state": "running"}
    thread.start()
    return {"state": "running"}


def get(db: Database, manuscript: dict, board_id: str, config: dict) -> dict:
    board = _board(db, manuscript, board_id)
    versions = loads(board["versions"], [])
    topics = loads(board["topics"], {})
    view = colour(versions, topics)
    return {"id": board["id"], "file": board["file"], "title": board["title"],
            "created_at": board["created_at"],
            "versions": [{k: v.get(k) for k in ("key", "label", "as_of", "file",
                                                 "version_no", "recorded_at")}
                         for v in versions],
            "units": view["versions"], "topics": view["topics"],
            "missing": view["missing"], "done": done_ids(db, board_id),
            "match": {"state": board["match_state"], "error": board["match_error"],
                      "started_at": board["match_started_at"],
                      "matched_at": board["matched_at"], "model": board["model"],
                      "cost_usd": board["cost_usd"]},
            "estimate": estimate(versions, config)}


# ------------------------------------------------------------ transport

def dispatch(method: str, params: dict[str, Any], workspace: str | None = None,
             config: dict | None = None, background: bool = True) -> Any:
    """The page's API (`/api/boards`). Every method names the manuscript.
    `config` defaults to the project's; `background=False` runs a match
    inside the request (tests, the CLI)."""
    from . import api

    if method not in METHODS:
        raise ValueError(f"unknown method '{method}'")
    db = api.open_db(workspace)
    manuscript = api.get_manuscript(db, params.get("manuscript"))
    cfg = config if config is not None else api.load_config(workspace)
    if method == "essays":
        return essays(manuscript)
    if method == "history":
        return history(db, manuscript, str(params["file"]))
    if method == "resolve":
        got = resolve(db, manuscript, str(params["file"]), str(params["as_of"]),
                      params.get("past_file") or None)
        got.pop("text", None)
        return got
    if method == "list":
        return list_boards(db, manuscript)
    if method == "create":
        return create(db, manuscript, str(params.get("file") or ""),
                      list(params.get("versions") or []))
    board_id = str(params.get("board") or "")
    if method == "get":
        return get(db, manuscript, board_id, cfg)
    if method == "match":
        if background:
            return start_match(workspace, manuscript, board_id, cfg,
                               confirm=bool(params.get("confirm")))
        board = _board(db, manuscript, board_id)
        cost = estimate(loads(board["versions"], []), cfg)
        if cost["over_line"] and not params.get("confirm"):
            return {"state": "", "needs_confirm": True, "estimate": cost}
        out = run_match(db, manuscript, board_id, cfg)
        return {"state": "done", **out}
    if method == "mark":
        return mark(db, manuscript, board_id, str(params["para"]),
                    bool(params.get("done")))
    return remove(db, manuscript, board_id)
