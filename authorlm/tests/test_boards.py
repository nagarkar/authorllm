"""Merge boards (`boards.py`, `/api/boards`): an essay beside one or two
past versions of it, coloured by the topics the versions share.

Source: the owner's ask of 2026-12-13, in their words: "1. The page should
have various boards. 2. Each board is initialized by selecting an essay,
and up to two versions for comparison against the current. 3. Trigger
button to run the topic matching algorithm and prompt against a topic
matching agent. 4. Once completed, show as we presently do in the claude
artifact. Same color codes, etc."

These checks pin: the paragraph split (kinds, and ids made from the
text so a mark stays on its paragraph; the one-time move of boards that
stored place ids), the colouring
(green shared, blue only here, plain unclassified), the reply check, the
storage (texts frozen at creation from version history, renames followed,
done marks kept in the database, removal), the background run (running,
done, failed, interrupted, the spend line), and the HTTP road.

Hermetic: a temp workspace, no network. The one model call is replayed
from tests/llm_cache/ (`match_replays_its_recording`). To re-record it
after a prompt change, run with BOARDS_RECORD_ENV=<path to authorlm/.env>:
one live call to the board model, a few cents.
Run: python3 tests/test_boards.py
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

os.environ["AUTHORLM_CONFIG"] = "/nonexistent/authorlm-test/config.toml"
os.environ["AUTHORLM_ENV"] = os.environ.get("BOARDS_RECORD_ENV",
                                            "/nonexistent/authorlm-test/.env")
os.environ["AUTHORLM_CLIENT"] = "none"

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from authorlm import api, boards, revisions  # noqa: E402
from authorlm.db import Database  # noqa: E402

PASSED = 0
CACHE = REPO / "tests" / "llm_cache"
MODEL = "anthropic/claude-sonnet-5"


def check(label: str, cond: bool, detail: object = "") -> None:
    global PASSED
    print(f"  [{'ok' if cond else 'FAIL'}] {label}"
          + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        raise AssertionError(label)
    PASSED += 1


AUG = """# Morals

The burning house: whom do you save, the child or the painting?

A rule is a hypothesis, tested by the life that keeps it.

![A house on fire](house.png)
"""

OCT = """# Ethics

The burning house: you can carry out one, the child or the Rembrandt.

A rule is only a hypothesis; a life is the experiment.

Epictetus kept an iron lamp so that a thief would not take much.[^1]

[^1]: Discourses, book one.
"""

NOW = """# Ethics

## The house

You can save the child or the Rembrandt from the burning house.

Epictetus and his iron lamp: own what no thief wants.

## Kindness

Kindness is the shortest road between two people.
"""


# A board made by `_board` holds AUG, OCT and NOW as versions a, b and t;
# ID turns a place label ("t.2", what the model sees) into the paragraph's
# id on that board.
ID = boards.place_to_text_ids([{"key": "a", "text": AUG}, {"key": "b", "text": OCT},
                               {"key": "t", "text": NOW}])


def _toc(name: str) -> str:
    return f'[[chapter]]\nfile = "{name}"\n'


def _book(root: Path, name: str):
    """A manuscript with ethics.md on disk, and version history: 2 Aug
    (the essay was morals.md then) and 2 Oct (ethics.md)."""
    ws = root / name
    (ws / ".authorlm").mkdir(parents=True)
    ms = ws / "book"
    ms.mkdir()
    (ms / "toc.toml").write_text(_toc("ethics.md"), encoding="utf-8")
    (ms / "ethics.md").write_text(NOW, encoding="utf-8")
    db = Database(ws / ".authorlm" / "authorlm.db")
    manuscript = dict(api.register_manuscript(db, "book", str(ms)))
    for files, stamp in (({"toc.toml": _toc("morals.md"), "morals.md": AUG},
                          "2026-08-02T18:00:00.000000Z"),
                         ({"toc.toml": _toc("ethics.md"), "ethics.md": OCT},
                          "2026-10-02T18:00:00.000000Z")):
        row = revisions.record_version(db, manuscript["id"], files, None)
        db.conn.execute("UPDATE manuscript_versions SET created_at = ? WHERE id = ?",
                        (stamp, row["id"]))
        db.conn.commit()
    return ws, db, manuscript


def _call(ws: Path, method: str, config: dict | None = None, **params):
    return boards.dispatch(method, {"manuscript": "book", **params},
                           workspace=str(ws), config=config or {},
                           background=False)


def _board(ws: Path) -> str:
    return _call(ws, "create", file="ethics.md",
                 versions=[{"as_of": "2026-10-02"},
                           {"as_of": "2026-08-02", "file": "morals.md"}])["id"]


# ------------------------------------------------------------ paragraphs

def segment_names_kinds_and_ids() -> None:
    paras = boards.segment(OCT, "b")
    check("blocks carry place labels within the version, headings included",
          [p["ref"] for p in paras] == [f"b.{n}" for n in range(5)])
    check("an id is the version's key and a hash of the text",
          all(p["id"].startswith("b:") and len(p["id"]) == 12 for p in paras), paras[0]["id"])
    moved = boards.segment("# Ethics\n\nA new opening paragraph.\n\n" + OCT.split("\n\n", 1)[1], "b")
    check("a paragraph keeps its id when another is put in before it",
          moved[2]["id"] == paras[1]["id"] and moved[2]["ref"] == "b.2")
    rewrapped = boards.segment(OCT.replace("one, the child", "one,\nthe child  "), "b")
    check("rewrapping a paragraph keeps its id", rewrapped[1]["id"] == paras[1]["id"])
    reworded = boards.segment(OCT.replace("Rembrandt", "Vermeer"), "b")
    check("changing its words makes it a new paragraph", reworded[1]["id"] != paras[1]["id"])
    twice = boards.segment("* * *\n\nOne.\n\n* * *", "t")
    check("a repeated block gets :2, so ids stay unique",
          twice[2]["id"] == twice[0]["id"] + ":2")
    check("a one-line # block is a heading", paras[0].get("head") is True)
    check("a footnote body is a note", paras[4]["k"] == "note")
    check("an image is a tag", boards.segment(AUG, "a")[3]["k"] == "tag")
    check("a paragraph knows the heading it sits under",
          paras[1]["h"] == "Ethics" and paras[1]["k"] == "p")


def match_input_carries_ids_and_no_date() -> None:
    versions = [{"key": "a", "label": "2 Aug 2026", "text": AUG},
                {"key": "t", "label": "Current (13 Dec 2026)", "text": NOW}]
    text = boards.match_input(versions)
    check("each paragraph is shown with its id", "[a.1] The burning house" in text)
    check("a heading is shown as a heading", "## Ethics   [t.0]" in text)
    check("a tag is marked", "[a.3] (tag)" in text)
    check("today's column is named today, not dated (a stable request)",
          "VERSION today (t)" in text and "13 Dec" not in text)


# ------------------------------------------------------------ colouring

def colour_marks_shared_only_here_and_plain() -> None:
    versions = [{"key": "a", "label": "2 Aug 2026", "text": AUG},
                {"key": "b", "label": "2 Oct 2026", "text": OCT},
                {"key": "t", "label": "Current", "text": NOW}]
    given = {"a.1": ["T1"], "a.2": ["T2"], "a.3": [],
             "b.1": ["T1"], "b.2": ["T2"], "b.3": ["T3"], "b.4": ["T3", "T9"],
             "t.2": ["T1"], "t.5": ["T4"]}
    topics = {"topics": [{"id": "T1", "label": "The burning house"},
                         {"id": "T2", "label": "Rules as hypotheses"},
                         {"id": "T3", "label": "Epictetus's lamp"},
                         {"id": "T4", "label": "Kindness"}],
              "paras": {ID[ref]: tp for ref, tp in given.items()}}
    view = boards.colour(versions, topics)
    by = {p["ref"]: p for v in view["versions"] for p in v["paras"]}
    check("a topic in three versions is green, naming the others in board order",
          by["b.1"]["c"] == "g" and by["b.1"]["in"] == ["a", "t"])
    check("a topic in two older versions is green", by["a.2"]["c"] == "g"
          and by["a.2"]["in"] == ["b"])
    check("a topic only in this version is blue", by["t.5"]["c"] == "b"
          and by["t.5"]["in"] == [])
    check("a paragraph given [] is plain", by["a.3"]["c"] == "n")
    check("an unknown topic id is dropped", by["b.4"]["tp"] == ["T3"])
    check("headings are not coloured", "c" not in by["t.1"])
    check("a paragraph the match left out is named and plain",
          view["missing"] == [ID["t.3"]] and by["t.3"]["c"] == "n")
    check("before any match nothing is missing and all is plain",
          boards.colour(versions, {})["missing"] == []
          and all(p.get("c") == "n" for v in boards.colour(versions, {})["versions"]
                  for p in v["paras"] if not p.get("head")))


def check_reply_keeps_only_the_boards_ids() -> None:
    versions = [{"key": "a", "label": "x", "text": AUG}]
    got = boards.check_reply({"topics": [{"id": "T1", "label": "House"}, {"id": "", "label": "x"}],
                              "paras": {"a.1": ["T1", "T7"], "a.0": ["T1"], "z.4": ["T1"]}},
                             versions)
    check("a topic without an id is dropped", got["topics"] == [{"id": "T1", "label": "House"}])
    check("place labels become ids; headings, foreign labels and unknown topics go",
          got["paras"] == {ID["a.1"]: ["T1"]}, got["paras"])
    got = boards.check_reply({"topics": [{"id": "T1", "label": "House"}, {"id": "T2", "label": "Picture"}],
                              "paras": {"a.1": ["T1"], "a.3": ["T2"]}}, versions)
    check("a tag is unclassified whatever the model said, and a topic left unused goes",
          got["paras"][ID["a.3"]] == [] and [t["id"] for t in got["topics"]] == ["T1"])
    try:
        boards.check_reply({"topics": "no"}, versions)
        check("a reply of the wrong shape is a ValueError", False)
    except ValueError:
        check("a reply of the wrong shape is a ValueError", True)


# ------------------------------------------------------------ storage

def a_board_freezes_texts_from_history(root: Path) -> None:
    ws, db, manuscript = _book(root, "store")
    days = _call(ws, "history", file="ethics.md")
    # No rename was recorded (docs.names_of knows none), so the 2 August text
    # under its old name is reached by day and file, below.
    check("history lists the days the essay's text changed under its names",
          [d["as_of"] for d in days] == ["2026-10-02"] and days[0]["words"] == 43, days)
    missing = _call(ws, "resolve", file="ethics.md", as_of="2026-08-02")
    check("a day before a rename the version does not hold says so, with its files",
          missing["found"] is False and "morals.md" in missing["book"], missing)
    got = _call(ws, "resolve", file="ethics.md", as_of="2026-08-02", past_file="morals.md")
    check("naming the file it was in then finds it", got["found"] and got["file"] == "morals.md")
    board_id = _board(ws)
    row = dict(db.one("SELECT * FROM boards WHERE id = ?", (board_id,)))
    versions = json.loads(row["versions"])
    check("versions are oldest first, keyed a, b, then t for the current text",
          [v["key"] for v in versions] == ["a", "b", "t"]
          and [v["as_of"] for v in versions[:2]] == ["2026-08-02", "2026-10-02"])
    check("the texts are frozen into the board",
          versions[0]["text"] == AUG and versions[1]["text"] == OCT and versions[2]["text"] == NOW)
    (Path(manuscript["path"]) / "ethics.md").write_text("# Ethics\n\nRewritten.\n", encoding="utf-8")
    g = _call(ws, "get", board=board_id)
    check("a later edit on disk does not move the board's paragraphs",
          g["units"][2]["paras"][2]["x"].startswith("You can save the child"))
    check("the board names its title from the essay's heading", g["title"] == "Ethics")
    try:
        _call(ws, "create", file="ethics.md", versions=[])
        check("a board needs at least one past version", False)
    except ValueError:
        check("a board needs at least one past version", True)


def done_marks_live_in_the_database(root: Path) -> None:
    ws, db, _ = _book(root, "marks")
    board_id = _board(ws)
    _call(ws, "mark", board=board_id, para=ID["t.2"], done=True)
    _call(ws, "mark", board=board_id, para=ID["a.1"], done=True)
    out = _call(ws, "mark", board=board_id, para=ID["a.1"], done=False)
    check("a tick and an untick land; the answer is the done set", out["done"] == [ID["t.2"]])
    fresh = Database(ws / ".authorlm" / "authorlm.db")
    check("another connection (another device) reads the same marks",
          boards.done_ids(fresh, board_id) == [ID["t.2"]])
    check("an untick keeps its row", db.one(
        "SELECT done FROM board_marks WHERE board_id = ? AND para_id = ?",
        (board_id, ID["a.1"]))["done"] == 0)
    try:
        _call(ws, "mark", board=board_id, para="t.2", done=True)
        check("a place label is not an id: a LookupError", False)
    except LookupError:
        check("a place label is not an id: a LookupError", True)
    listed = _call(ws, "list")
    check("the list counts handled paragraphs (tags left out before a match)",
          listed[0]["handled"] == 1 and listed[0]["total"] == 9, listed)
    _call(ws, "remove", board=board_id)
    check("a removed board leaves the list; its row stays",
          _call(ws, "list") == [] and db.one("SELECT removed_at FROM boards WHERE id = ?",
                                             (board_id,))["removed_at"])


def boards_with_place_ids_move_once(root: Path) -> None:
    """A board stored before ids came from the text: its topic match and
    marks name places ("t.2"); opening the workspace rewrites them."""
    ws, db, _ = _book(root, "move")
    board_id = _board(ws)
    db.update("boards", board_id, {"topics": json.dumps(
        {"topics": [{"id": "T1", "label": "House"}], "paras": {"t.2": ["T1"], "a.1": ["T1"]}}),
        "match_state": "done"})
    db.insert("board_marks", {**boards.ko_fields("bmk"), "board_id": board_id,
                              "para_id": "t.5", "done": 1, "updated_at": "x"})
    db.conn.execute("ALTER TABLE boards DROP COLUMN para_ids")
    db.conn.commit()
    db.conn.close()
    moved = Database(ws / ".authorlm" / "authorlm.db")
    row = moved.one("SELECT topics, para_ids FROM boards WHERE id = ?", (board_id,))
    check("the stored match is keyed by text ids, the column marks the move",
          json.loads(row["topics"])["paras"] == {ID["t.2"]: ["T1"], ID["a.1"]: ["T1"]}
          and row["para_ids"] == "text")
    check("a done mark moves to its paragraph's id",
          boards.done_ids(moved, board_id) == [ID["t.5"]])
    g = _call(ws, "get", board=board_id)
    check("the moved board still shows its colours",
          next(p for p in g["units"][2]["paras"] if p["ref"] == "t.2")["c"] == "g")
    again = Database(ws / ".authorlm" / "authorlm.db")
    check("the move runs once", boards.done_ids(again, board_id) == [ID["t.5"]])


# ------------------------------------------------------------ the model

def match_replays_its_recording(root: Path) -> None:
    ws, db, _ = _book(root, "replay")
    board_id = _board(ws)
    config = {"llm": {"enabled": True, "cache_dir": str(CACHE)},
              "boards": {"model": MODEL}}
    out = _call(ws, "match", config=config, board=board_id)
    check("the match is stored", out["state"] == "done" and out["topics"] >= 3, out)
    g = _call(ws, "get", config=config, board=board_id)
    by = {p["ref"]: p for u in g["units"] for p in u["paras"]}
    check("the burning house is green in every version",
          all(by[i]["c"] == "g" for i in ("a.1", "b.1", "t.2")),
          {i: by[i].get("tp") for i in ("a.1", "b.1", "t.2")})
    check("kindness, only in today's text, is blue", by["t.5"]["c"] == "b", by["t.5"])
    check("the image tag is plain", by["a.3"]["c"] == "n")
    check("every paragraph came back", g["missing"] == [], g["missing"])
    check("the run's model is recorded", g["match"]["model"] == MODEL)


def estimate_and_the_spend_line(root: Path) -> None:
    ws, _, _ = _book(root, "line")
    board_id = _board(ws)
    cheap = {"boards": {"model": MODEL}}
    est = _call(ws, "get", config=cheap, board=board_id)["estimate"]
    check("the estimate names the model, paragraphs and a dollar figure",
          est["model"] == MODEL and est["paragraphs"] == 10 and est["usd"] is not None
          and est["over_line"] is False, est)
    tight = {"boards": {"model": MODEL}, "usage": {"expensive_usd": 0.0001}}
    out = _call(ws, "match", config=tight, board=board_id)
    check("a run over the line waits for the owner's confirmation",
          out.get("needs_confirm") is True and out["estimate"]["over_line"])
    db = Database(ws / ".authorlm" / "authorlm.db")
    m = api.get_manuscript(db, "book")
    out = boards.start_match(str(ws), m, board_id, tight)
    check("the background road waits too, and starts nothing",
          out.get("needs_confirm") is True
          and db.one("SELECT match_state FROM boards WHERE id = ?", (board_id,))["match_state"] == "")


def background_run_states(root: Path) -> None:
    ws, db, manuscript = _book(root, "bg")
    board_id = _board(ws)
    gate = threading.Event()
    real = boards.run_match

    def fake(db_, m, bid, config):
        gate.wait(5)
        if config.get("fail"):
            raise RuntimeError("vendor said no")
        db_.update("boards", bid, {"topics": json.dumps(
            {"topics": [{"id": "T1", "label": "House"}],
             "paras": {ID["t.2"]: ["T1"], ID["a.1"]: ["T1"]}}),
            "match_state": "done", "model": "fake"})
        return {}

    boards.run_match = fake
    try:
        calls: list[int] = []
        counted = fake

        def fake(db_, m, bid, config):  # noqa: F811 — counts the runs
            calls.append(1)
            return counted(db_, m, bid, config)
        boards.run_match = fake
        # A slow estimate holds every tap between reading the board and
        # claiming it, where two taps used to both see it idle.
        quick = boards.estimate
        boards.estimate = lambda v, c: (time.sleep(0.3), quick(v, c))[1]
        taps = [threading.Thread(target=boards.start_match,
                                 args=(str(ws), manuscript, board_id, {}))
                for _ in range(4)]
        for t in taps:
            t.start()
        for t in taps:
            t.join()
        boards.estimate = quick
        out = boards.start_match(str(ws), manuscript, board_id, {})
        check("a start returns at once, running", out["state"] == "running")
        check("while it runs the board says running",
              _call(ws, "get", board=board_id)["match"]["state"] == "running")
        check("a second start leaves the running one alone",
              boards.start_match(str(ws), manuscript, board_id, {})["state"] == "running")
        gate.set()
        for _ in range(50):
            if _call(ws, "get", board=board_id)["match"]["state"] != "running":
                break
            time.sleep(0.05)
        g = _call(ws, "get", board=board_id)
        check("four taps at once start one billed run", len(calls) == 1, calls)
        check("then it is done and the paragraphs are coloured",
              g["match"]["state"] == "done"
              and next(p for p in g["units"][2]["paras"] if p["ref"] == "t.2")["c"] == "g")
        boards.start_match(str(ws), manuscript, board_id, {"fail": True})
        for _ in range(50):
            if _call(ws, "get", board=board_id)["match"]["state"] != "running":
                break
            time.sleep(0.05)
        g = _call(ws, "get", board=board_id)
        check("a failed run says why and keeps the last good match",
              g["match"]["state"] == "failed" and "vendor said no" in g["match"]["error"]
              and g["topics"] == {"T1": "House"}, g["match"])
    finally:
        boards.run_match = real
    db.conn.execute("UPDATE boards SET match_state = 'running', match_owner = '999999:dead' "
                    "WHERE id = ?", (board_id,))
    db.conn.commit()
    g = _call(ws, "get", board=board_id)
    check("a run whose server is gone reads as interrupted",
          g["match"]["state"] == "failed" and "interrupted" in g["match"]["error"])


def http_road(root: Path) -> None:
    from http.server import ThreadingHTTPServer
    from authorlm import audiobook_server

    ws, _, _ = _book(root, "http")
    board_id = _board(ws)
    server = ThreadingHTTPServer(("127.0.0.1", 0),
                                 audiobook_server.make_handler(str(ws), "book"))
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def post(method: str, **params):
        req = urllib.request.Request(
            f"http://127.0.0.1:{server.server_port}/api/boards",
            data=json.dumps({"method": method, "params": params}).encode(),
            headers={"Content-Type": "application/json"})
        try:
            return json.loads(urllib.request.urlopen(req).read())
        except urllib.error.HTTPError as err:
            return json.loads(err.read())
    try:
        listed = post("list")
        check("/api/boards lists the manuscript's boards (the -m default)",
              listed["ok"] and listed["result"][0]["id"] == board_id)
        marked = post("mark", board=board_id, para=ID["b.1"], done=True)
        check("/api/boards marks a paragraph done", marked["result"]["done"] == [ID["b.1"]])
        got = post("get", board=board_id)
        check("/api/boards serves the board with its done marks",
              got["ok"] and got["result"]["done"] == [ID["b.1"]]
              and len(got["result"]["units"]) == 3)
        bad = post("nope")
        check("an unknown method is a 400 with the reason",
              bad["ok"] is False and "unknown method" in bad["error"])
    finally:
        server.shutdown()


def main() -> int:
    from authorlm import paths
    paths.load_env()   # nothing, unless BOARDS_RECORD_ENV names a keys file
    segment_names_kinds_and_ids()
    match_input_carries_ids_and_no_date()
    colour_marks_shared_only_here_and_plain()
    check_reply_keeps_only_the_boards_ids()
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        a_board_freezes_texts_from_history(root)
        done_marks_live_in_the_database(root)
        boards_with_place_ids_move_once(root)
        match_replays_its_recording(root)
        estimate_and_the_spend_line(root)
        background_run_states(root)
        http_road(root)
    print(f"\n{PASSED} checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
