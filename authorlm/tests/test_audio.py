"""The audiobook export (docs/audiobook-pipeline-design.md), hermetic.

The shared fixture `tests/fixtures/audiobook/` is one complete book
folder — sources, `_audio/audiobook.toml`, `_audio/cast.md`, and the
JSON the export writes from them. This suite asserts the export
reproduces that JSON from the sources; audiostation's Rust tests read
the same folder and assert they can load it. One commit changes both.

Run: python3 tests/test_audio.py
"""

from __future__ import annotations
from urllib.parse import quote

import os

# Offline suite: pin the project-config and .env lookups away from the
# real ones. Without this a checkout's config.toml (llm enabled, keys in
# .env) is picked up by every test process and the suite makes live,
# billed model calls — and asserts against whatever they return.
os.environ["AUTHORLM_CONFIG"] = "/nonexistent/authorlm-test/config.toml"
os.environ["AUTHORLM_ENV"] = "/nonexistent/authorlm-test/.env"
# And pin client provenance OFF. The suites run INSIDE a Claude Code
# Bash call, so CLAUDE_CODE_SESSION_ID is in their own environment and
# the claude-code adapter would stamp the developer's live chat into
# every fixture row — tests passing for the wrong reason. Same failure
# mode as a leaked config, so it gets the same treatment: pin it.
os.environ["AUTHORLM_CLIENT"] = "none"
os.environ.pop("ELEVENLABS_API_KEY", None)


def _assert_offline() -> None:
    import os as _os

    from authorlm import paths as _paths

    assert not _paths.config_path().exists(), (
        f"test isolation broken: reading the real config at "
        f"{_paths.config_path()}")
    assert _paths.load_env() == [], "test isolation broken: .env was loaded"
    assert not _os.environ.get("ELEVENLABS_API_KEY"), (
        "test isolation broken: an ElevenLabs key is in the environment")


import builtins
import contextlib
import io
import json
import re
import shutil
import struct
import sys
import tempfile
import urllib.error
import tomllib
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from authorlm import api, audio, filtering, filters, passes, pronunciations  # noqa: E402
from authorlm.cli import main as cli_main  # noqa: E402
from authorlm.normalize import normalize_markdown  # noqa: E402
from authorlm.export import strip_voice_lines, VOICE_LINE  # noqa: E402

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "audiobook"
PASSED = 0


def check(label: str, condition: bool, context: str = "") -> None:
    global PASSED
    assert condition, f"FAIL: {label}\n{context}"
    PASSED += 1
    print(f"  ok: {label}")


def run_cli(*argv: str) -> tuple[str, int]:
    out = io.StringIO()
    code = 0
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        try:
            cli_main(list(argv))
        except SystemExit as err:
            if isinstance(err.code, int) or err.code is None:
                code = err.code or 0
            else:
                # `raise SystemExit("message")` prints the message at exit,
                # outside the redirect — capture it here.
                out.write(str(err.code))
                code = 1
    return out.getvalue(), code


def _png(path: Path, size: int = 2400, color_type: int = 2) -> None:
    w = h = size
    px = 3 if color_type == 2 else 1
    raw = b"".join(b"\x00" + bytes([120] * px) * w for _ in range(h))

    def chunk(t: bytes, d: bytes) -> bytes:
        return (struct.pack(">I", len(d)) + t + d
                + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF))
    png = (b"\x89PNG\r\n\x1a\n"
           + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, color_type, 0, 0, 0))
           + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))
    path.write_bytes(png)


def _jpeg(path: Path, w: int, h: int, comps: int = 3) -> None:
    """A JPEG header with one SOF0 marker — enough for image_info."""
    sof = struct.pack(">BBHBHHB", 0xFF, 0xC0, 8 + 3 * comps, 8, h, w, comps)
    sof += b"".join(bytes([i + 1, 0x11, 0]) for i in range(comps))
    path.write_bytes(b"\xff\xd8" + b"\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00"
                     b"\x01\x00\x01\x00\x00" + sof + b"\xff\xd9")


def _workspace(book: Path) -> tuple[Path, str]:
    ws = Path(tempfile.mkdtemp(prefix="authorlm-audio-ws-"))
    out, code = run_cli("-w", str(ws), "init", "--name", "Scratch", "--path",
                        str(book), "--author", "Chinmay Nagarkar",
                        "--copyright-owner", "Chinmay Nagarkar")
    assert code == 0, out
    out, code = run_cli("-w", str(ws), "manuscript", "set", "--narrator",
                        "Adam Stone", "--publisher", "Chinmay Nagarkar",
                        "--copyright-year", "2026", "--language", "en")
    assert code == 0, out
    return ws, out


def _book_copy() -> Path:
    root = Path(tempfile.mkdtemp(prefix="authorlm-audio-book-"))
    shutil.copytree(FIXTURE, root, dirs_exist_ok=True)
    return root


def _manuscript(ws: Path) -> dict:
    db = api.open_db(str(ws))
    return api.get_manuscript(db, "Scratch"), db


def _strip(d: dict) -> dict:
    return {k: v for k, v in d.items()
            if k not in ("generatedAt", "pronunciationDictionary")}


# --------------------------------------------------------------- units

def check_text_rules() -> None:
    cfg = audio.load_config(FIXTURE)
    text, warnings = audio.speech_text(
        "**Bold** and *italic* and __under__ with a [link](http://x), "
        "a note[^F1], `code`, and $E=mc^2$.", cfg)
    check("bold, italic, links, footnote refs, code strip to plain text",
          text == "Bold and italic and under with a link, a note, code, "
                  "and E=mc^2.", text)
    text, _ = audio.speech_text(
        'He calls it "the principle of novelty" (*PR* 31). Pages '
        '"in two" (*PR* 34–35) and "the preface" (*PR* ix), (*PR* 4).', cfg)
    check("in-text page citations like (*PR* 31) are not spoken",
          "PR" not in text and "34" not in text and "ix)" not in text, text)
    check("inline math warns once per span", warnings == [
        "inline math $E=mc^2$ read as written"], str(warnings))
    strict = json.loads(json.dumps(cfg))
    strict["text"]["inline_math"] = "refuse"
    try:
        audio.speech_text("a $x$ b", strict)
        check("inline_math = refuse refuses", False)
    except audio.AudioError as err:
        check("inline_math = refuse refuses by name", "$x$" in str(err))
    check("normalize keeps curly quotes and dashes",
          audio.normalize("“a” — b") == "“a” — b")
    check("normalize folds NBSP and collapses runs",
          audio.normalize("a b   c\n\nd") == "a b c d")
    blocks = audio.blocks_of(
        "# **Title**\n\n[Voice: x]\npara one\n\n---\n\n- a\n- b\n\n"
        "> quoted\n\n[^F1]: note\n\n[Illustration: a field]\n\n"
        "![](_illustrations/x.jpg)\n\n| a | b |\n| --- | --- |\n| 1 | 2 |\n")
    kinds = [b["kind"] for b in blocks]
    check("blocks classify heading, voice, paragraph, rule, list, quote, "
          "footnote, illustration, image, table",
          kinds == ["heading", "voice", "paragraph", "rule", "list", "quote",
                    "footnote", "illustration", "illustration", "table"],
          str(kinds))
    check("a tag directly above its paragraph is peeled off as its own block",
          blocks[1]["text"] == "[Voice: x]" and blocks[2]["text"] == "para one"
          and blocks[2]["line"] == 4, str(blocks[1:3]))
    units = passes.paragraphs_of("p1\n\n[Voice: a]\n\np2\n\n[Voice: b]")
    check("a unit is the paragraph plus the tag line above it",
          units == ["p1", "[Voice: a]\n\np2", "[Voice: b]"], str(units))
    check("reader outputs drop voice lines",
          strip_voice_lines("a\n[Voice: x | speed=0.9]\nb") == "a\nb")
    check("VOICE_LINE is case-insensitive and full-line",
          bool(VOICE_LINE.match("[voice: herdsman]"))
          and not VOICE_LINE.match("text [Voice: x]"))


def check_voice_tags() -> None:
    tag = audio.parse_voice_tag("[Voice: herdsman | stability=0.6 | speed=0.92]")
    check("tag parses key and overrides",
          tag == {"key": "herdsman", "overrides": {"stability": 0.6,
                                                   "speed": 0.92}}, str(tag))
    check("a non-tag line is None", audio.parse_voice_tag("Harken.") is None)
    for bad, why in (("[Voice: The Dead]", "not a cast key"),
                     ("[Voice: x | pitch=2]", "override is name=value"),
                     ("[Voice: x | speed=9]", "outside"),
                     ("[Voice: x | speed=fast]", "must be a number")):
        try:
            audio.parse_voice_tag(bad)
            check(f"{bad} refused", False)
        except audio.AudioError as err:
            check(f"{bad} refused: {why}", why in str(err), str(err))


def check_cast() -> None:
    rows, warnings = pronunciations.parse_cast(audio.SEED_CAST)
    check("the seed cast has one narrator row with no voice id",
          [r["key"] for r in rows] == ["narrator"] and rows[0]["voice_id"] == "")
    text = audio.set_cast_row(audio.SEED_CAST, {
        "key": "herdsman", "voice": "Adam", "voice_id": "v1", "model": "",
        "stability": "0.65", "similarity": "0.8", "speed": "0.97",
        "note": "x"})
    rows, _w = pronunciations.parse_cast(text)
    check("set_cast_row appends after the last row",
          [r["key"] for r in rows] == ["narrator", "herdsman"])
    again = audio.set_cast_row(text, {"key": "herdsman", "voice": "Julian",
                                      "voice_id": "v2"})
    rows2, _w = pronunciations.parse_cast(again)
    check("set_cast_row replaces the row with the same key in place",
          [r["key"] for r in rows2] == ["narrator", "herdsman"]
          and rows2[1]["voice_id"] == "v2" and again.count("\n") == text.count("\n"))
    check("prose before and after the table is untouched",
          again.startswith("# **Cast**") and "the rest of this file is yours"
          in again)
    try:
        audio.set_cast_row(text, {"key": "Bad Key", "voice_id": "v"})
        check("a bad key is refused", False)
    except audio.AudioError as err:
        check("a bad key is refused by name", "Bad Key" in str(err))
    shifted, warnings = pronunciations.parse_cast(
        "| Key | Voice |\n| --- | --- |\n| a\\|b | x | y | z | 1 | 1 | 1 | n |\n")
    check("a row carrying a pipe is skipped and named",
          shifted == [] and warnings and "'|'" in warnings[0], str(warnings))


def check_config() -> None:
    root = Path(tempfile.mkdtemp(prefix="authorlm-audio-cfg-"))
    (root / audio.AUDIO_DIR).mkdir()
    cfg_path = root / audio.AUDIO_DIR / audio.CONFIG_FILENAME
    cfg_path.write_text(audio.DEFAULT_CONFIG_TEXT, encoding="utf-8")
    cfg = audio.load_config(root)
    # #173 requires explicit role declarations; only non-voice settings default.
    check("the seeded toml parses to its explicit configuration",
          cfg == tomllib.loads(audio.DEFAULT_CONFIG_TEXT), json.dumps(cfg))
    for bad, why in (("[text]\nfootnote = \"drop\"\n", "unknown key text.footnote"),
                     ("[text]\nfootnotes = \"read\"\n", "one of drop, inline, end"),
                     ("[tts]\nquality = \"wav\"\n", "one of"),
                     ("[headings]\ngap_ms = { h7 = 1 }\n", "unknown key headings.gap_ms.h7"),
                     ("[voices]\nx = 1\n", "unknown table"),
                     ("[text]\nparagraph_gap_ms = \"700\"\n", "must be an integer")):
        cfg_path.write_text(bad, encoding="utf-8")
        try:
            audio.load_config(root)
            check(f"config refuses {bad.strip()!r}", False)
        except audio.AudioError as err:
            check(f"config refuses {bad.strip()!r} by name", why in str(err),
                  str(err))
    cfg_path.write_text('[text]\nvoice = "narrator"\nparagraph_gap_ms = 900\n'
                        '[headings]\nvoice = "narrator"\n'
                        '[credits]\nvoice = "narrator"\n', encoding="utf-8")
    cfg = audio.load_config(root)
    check("explicit voices with partial non-voice settings take the remaining defaults",
          cfg["text"]["paragraph_gap_ms"] == 900
          and cfg["headings"]["gap_ms"]["h1"] == 3250)
    shutil.rmtree(root, ignore_errors=True)


def check_credits_and_cover() -> None:
    meta = {"title": "T", "subtitle": "", "author": "A", "narrator": "N",
            "publisher": "P", "copyright_year": 2026, "copyright_owner": "O",
            "language": "en"}
    text = audio.render_credit(audio._CONFIG_DEFAULTS["credits"]["opening"],
                               meta, "opening")
    check("an empty subtitle vanishes with its punctuation",
          text == "T. Written by A. Narrated by N.", text)
    try:
        audio.render_credit("{title} by {author} for {publisher}",
                            {**meta, "publisher": ""}, "closing")
        check("a missing required placeholder is an error", False)
    except audio.AudioError as err:
        check("a missing required placeholder names the field and the verb",
              "publisher" in str(err) and "manuscript set --publisher" in str(err))
    try:
        audio.render_credit("{titel}", meta, "opening")
        check("an unknown placeholder is an error", False)
    except audio.AudioError as err:
        check("an unknown placeholder is named", "{titel}" in str(err))
    tmp = Path(tempfile.mkdtemp(prefix="authorlm-audio-img-"))
    _png(tmp / "sq.png", 2400)
    _png(tmp / "gray.png", 2400, color_type=0)
    _jpeg(tmp / "wide.jpg", 3000, 2000)
    _jpeg(tmp / "cmyk.jpg", 2400, 2400, comps=4)
    check("PNG header read: 2400x2400 rgb",
          audio.image_info(tmp / "sq.png") == {"width": 2400, "height": 2400,
                                               "format": "png", "color": "rgb"})
    check("JPEG SOF read: 3000x2000 rgb",
          audio.image_info(tmp / "wide.jpg") == {"width": 3000, "height": 2000,
                                                 "format": "jpg", "color": "rgb"})
    cfg = json.loads(json.dumps(audio._CONFIG_DEFAULTS))
    for name, expect in (("sq.png", []), ("gray.png", ["not RGB"]),
                         ("wide.jpg", ["not square", "at least 2400"]),
                         ("cmyk.jpg", ["cmyk, not RGB"])):
        cfg["cover"]["path"] = name
        _info, problems = audio.cover_problems(tmp, cfg)
        check(f"cover {name}: {expect or 'no problems'}",
              all(any(e in p for p in problems) for e in expect)
              and (bool(problems) == bool(expect)), str(problems))
    cfg["cover"]["path"] = ""
    check("no cover path is a named problem",
          "cover.path is empty" in audio.cover_problems(tmp, cfg)[1][0])
    shutil.rmtree(tmp, ignore_errors=True)


# ------------------------------------------------------------ fixture

def check_fixture_and_hash() -> None:
    book = _book_copy()
    ws, _out = _workspace(book)
    manuscript, db = _manuscript(ws)
    try:
        built = audio.build(manuscript)
        expected_book = json.loads((FIXTURE / "_audio" / "audiobook.json")
                                   .read_text(encoding="utf-8"))
        check("build reproduces the fixture's audiobook.json",
              _strip(built["book"]) == _strip(expected_book),
              json.dumps(_strip(built["book"]), indent=1)[:2000])
        for path in sorted((FIXTURE / "_audio" / "chapters").glob("*.json")):
            expected = json.loads(path.read_text(encoding="utf-8"))
            check(f"build reproduces {path.name}",
                  built["chapters"][path.stem] == expected,
                  json.dumps(built["chapters"][path.stem], indent=1)[:1500])
        sermons = built["chapters"]["sermons"]
        speech = [s for s in sermons["sections"] if s["type"] == "speech"]
        check("the essay default voice from audiobook.toml casts the headings and "
              "paragraphs", speech[0]["cast"] == "herdsman"
              and speech[0]["kind"] == "heading")
        dead = [s for s in speech if s["cast"] == "the_dead"]
        check("a [Voice:] tag casts the paragraph below it and no other",
              len(dead) == 1 and dead[0]["text"].startswith("“O Stranger"))
        over = [s for s in speech if s["speed"] == 0.92]
        check("an override applies to that paragraph only",
              len(over) == 1 and over[0]["cast"] == "herdsman")
        after = speech[speech.index(over[0]) + 1]
        check("a heading resets the cast and the override",
              after["kind"] == "heading" and after["speed"] == 0.97)
        check("footnote references and definitions are dropped",
              not any("citation" in s["text"] or "[^" in s["text"]
                      for s in speech))
        check("the applicable pronunciation rules ride each section",
              speech[2]["pronunciations"] == [{"term": "Basilides",
                                              "say": "buh-SIL-ih-deez"}])
        kindness = built["chapters"]["kindness"]
        texts = [s["text"] for s in kindness["sections"] if s["type"] == "speech"]
        check("[Omit: audio] drops and [Only: audio] keeps; display math drops",
              "This paragraph is for the ear only." in texts
              and not any("page only" in t or "int_0" in t for t in texts))
        check("about.md routes to the about-author slot, not the chapters",
              built["book"]["aboutAuthor"] == "chapters/about.json"
              and "about" not in [c["stem"] for c in built["book"]["chapters"]])
        check("title.md is not a chapter and feeds the credits",
              "title" not in built["chapters"]
              and next(s for s in built["chapters"]["_opening-credits"]["sections"]
                       if s["type"] == "speech")["text"]
              .startswith("Seven More Sermons To The Dead. Septem Plus"))
        check("the retail sample resolves to the first N paragraphs under "
              "the heading", built["book"]["retailSample"] == [
                  s["id"] for s in speech if s["kind"] == "paragraph"][1:4])
        silences = [s["durationMs"] for s in sermons["sections"]
                    if s["type"] == "silence"]
        check("silences: head gap 800 (not the H1's 3250), H2 2250 after a "
              "paragraph, 700 between paragraphs and after a heading (a "
              "heading straight after a heading keeps the larger 2250), rule "
              "1500 (max, not sum), tail gap 2000",
              silences == [800, 2250, 700, 2250, 700, 700, 700, 700, 2250, 700,
                           1500, 700, 2000],
              str(silences))

        # --- the five consequences of the hash (design §6) ---
        ids = {s["text"]: s["id"] for s in speech}
        (book / "sermons.md").write_text(
            (book / "sermons.md").read_text(encoding="utf-8")
            .replace("A quoted line.", "A quoted line, changed."),
            encoding="utf-8")
        rebuilt = audio.build(manuscript)
        new = {s["text"]: s["id"] for s in rebuilt["chapters"]["sermons"]["sections"]
               if s["type"] == "speech"}
        moved = {t for t in ids if t in new and new[t] != ids[t]}
        check("editing one paragraph moves one id and no other",
              moved == set() and "A quoted line, changed." in new
              and "A quoted line." not in new, str(moved))
        cast_path = book / "_audio" / "cast.md"
        cast_text = cast_path.read_text(encoding="utf-8")
        cast_path.write_text(cast_text.replace("| 0.65 | 0.8 | 0.97 |",
                                               "| 0.7 | 0.8 | 0.97 |"),
                             encoding="utf-8")
        rebuilt = audio.build(manuscript)
        new = {s["text"]: s["id"] for s in rebuilt["chapters"]["sermons"]["sections"]
               if s["type"] == "speech"}
        moved = {t for t in ids if t in new and new[t] != ids[t]}
        herdsman = {s["text"] for s in speech if s["cast"] == "herdsman"
                    and s["text"] in new}
        check("changing a cast row moves every id that role speaks and only "
              "those", moved == herdsman, f"{len(moved)} vs {len(herdsman)}")
        cast_path.write_text(cast_text, encoding="utf-8")
        pron_path = book / "pronunciations.md"
        pron_text = pron_path.read_text(encoding="utf-8")
        pron_path.write_text(pron_text.replace("| NOSS-tik |", "| NOS-tick |"),
                             encoding="utf-8")
        rebuilt = audio.build(manuscript)
        new = {s["text"]: s["id"] for s in rebuilt["chapters"]["sermons"]["sections"]
               if s["type"] == "speech"}
        moved = {t for t in ids if t in new and new[t] != ids[t]}
        check("changing one pronunciation moves only the paragraphs that "
              "contain the term",
              moved == {t for t in ids if "Gnostic" in t} and len(moved) == 1,
              str(moved))
        pron_path.write_text(pron_text, encoding="utf-8")
        (book / "sermons.md").write_text(
            (book / "sermons.md").read_text(encoding="utf-8")
            .replace("A quoted line, changed.", "A quoted line."),
            encoding="utf-8")
        again = audio.build(manuscript)
        check("the same sources give the same ids",
              {s["id"] for c in again["chapters"].values() for s in c["sections"]}
              == {s["id"] for c in built["chapters"].values() for s in c["sections"]})

        # --- export writes only what changed ---
        shutil.rmtree(book / "_audio" / "chapters")
        (book / "_audio" / "audiobook.json").unlink()
        first = audio.export(db, manuscript, resolve_dictionary=False)
        check("a fresh export writes every file",
              len(first["written"]) == 6 and not first["unchanged"],
              str(first))
        second = audio.export(db, manuscript, resolve_dictionary=False)
        check("a repeated export writes nothing", second["written"] == []
              and len(second["unchanged"]) == 6, str(second))
        (book / "kindness.md").write_text(
            (book / "kindness.md").read_text(encoding="utf-8")
            + "\nOne more paragraph.\n", encoding="utf-8")
        third = audio.export(db, manuscript, resolve_dictionary=False)
        check("editing one essay rewrites its chapter file alone",
              third["written"] == ["_audio/chapters/kindness.json"],
              str(third["written"]))
        check("a dictionary name without a key is a warning, not a refusal",
              any("no ELEVENLABS_API_KEY" in w for w in
                  audio.export(db, manuscript)["warnings"]))

        # --- the readiness report ---
        report = audio.check(db, manuscript)
        check("check reads audiostation's state read-only",
              report["state"]["sermons"] == {"generated": 0, "total": 12,
                                             "stitched": False}
              or report["state"]["sermons"]["total"] == 12,
              str(report["state"]))
        check("check names the short retail sample and nothing else blocks",
              [p for p in report["problems"] if "retail sample" not in p] == []
              and any("retail sample" in p for p in report["problems"]),
              str(report["problems"]))
        (book / "about.md").unlink()
        (book / "toc.toml").write_text(
            (book / "toc.toml").read_text(encoding="utf-8")
            .split("[[chapter]]\nfile = \"about.md\"")[0], encoding="utf-8")
        report = audio.check(db, manuscript)
        check("check blocks on a missing about.md",
              any("about.md" in p for p in report["problems"]))
        api.update_manuscript_metadata(db, manuscript, narrator="")
        report = audio.check(db, manuscript)
        check("check blocks on missing metadata by name",
              any("narrator is not set" in p for p in report["problems"]))
        try:
            audio.build(manuscript)
            check("a missing narrator refuses the credits", False)
        except audio.AudioError as err:
            check("a missing narrator refuses the credits by name",
                  "narrator" in str(err))
    finally:
        shutil.rmtree(book, ignore_errors=True)
        shutil.rmtree(ws, ignore_errors=True)


def check_cli_and_refusals() -> None:
    book = _book_copy()
    ws, _out = _workspace(book)
    try:
        out, code = run_cli("-w", str(ws), "audio", "init")
        check("audio init refuses when the files exist", code == 1
              and "already exist" in out, out)
        out, code = run_cli("-w", str(ws), "audio", "cast", "set", "the_dead",
                            "--voice-id", "3MTvEr8xCMCC2mL9ujrI",
                            "--stability", "0.55")
        rows, _w = pronunciations.parse_cast((book / "_audio" / "cast.md")
                                    .read_text(encoding="utf-8"))
        row = next(r for r in rows if r["key"] == "the_dead")
        check("audio cast set updates one field and keeps the rest",
              code == 0 and row["stability"] == "0.55"
              and row["note"] == "Weary; many as one", str(row))
        out, code = run_cli("-w", str(ws), "audio", "export", "--offline")
        check("audio export --offline writes and reports",
              code == 0 and "Wrote _audio/chapters/sermons.json" in out
              and "speech section(s)" in out, out)
        out, code = run_cli("-w", str(ws), "audio", "check")
        check("audio check exits 1 while a problem stands and shows state",
              code == 1 and "retail sample" in out and "sermons:" in out, out)
        (book / "sermons.md").write_text(
            (book / "sermons.md").read_text(encoding="utf-8")
            .replace("[Voice: the_dead]", "[Voice: ghost]"), encoding="utf-8")
        out, code = run_cli("-w", str(ws), "audio", "export", "--offline")
        check("an unknown cast key refuses the export by file and key",
              code == 1 and "sermons.md" in out and "'ghost'" in out, out)
        out, code = run_cli("-w", str(ws), "audio", "voices")
        check("a voice verb without a key names the variable",
              code == 1 and "ELEVENLABS_API_KEY" in out, out)
        out, code = run_cli("-w", str(ws), "manuscript", "set",
                            "--copyright-year", "26")
        check("copyright year must be four digits", code == 1
              and "four digits" in out, out)
        out, code = run_cli("-w", str(ws), "manuscript", "set",
                            "--language", "EN-us")
        check("language is normalized", code == 0 and "language: en-us" in out,
              out)
    finally:
        shutil.rmtree(book, ignore_errors=True)
        shutil.rmtree(ws, ignore_errors=True)


# ----------------------------------------------------------- ElevenLabs

class _Resp:
    def __init__(self, payload: bytes, headers: dict | None = None) -> None:
        self._payload = payload
        self.headers = headers or {}

    def read(self) -> bytes:
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _opener(log: list, routes: dict):
    def open_(req, timeout=0):
        body = json.loads(req.data.decode()) if req.data else None
        log.append((req.get_method(), req.full_url, body))
        for key, (payload, headers) in routes.items():
            if key in req.full_url and (not isinstance(payload, tuple)
                                        or payload[0] == req.get_method()):
                if isinstance(payload, tuple):
                    payload = payload[1]
                return _Resp(payload if isinstance(payload, bytes)
                             else json.dumps(payload).encode(), headers)
        raise AssertionError(f"unexpected {req.get_method()} {req.full_url}")
    return open_


def check_elevenlabs() -> None:
    log: list = []
    voice = {"voice_id": "v1", "model": "eleven_multilingual_v2",
             "stability": 0.6, "similarity": 0.75, "speed": 1.0}
    client = audio.ElevenLabs("k", opener=_opener(log, {
        "/text-to-speech/v1": (b"MP3", {"request-id": "req-1"}),
    }))
    audio_bytes, request_id = client.tts("hello", voice, "mp3_44100_64",
                                         previous_text="before",
                                         next_text="after",
                                         locators=[{"pronunciation_dictionary_id": "d",
                                                    "version_id": "v"}])
    method, url, body = log[-1]
    check("tts posts the voice settings, the neighbours and the locator",
          method == "POST" and url.endswith("output_format=mp3_44100_64")
          and body["previous_text"] == "before" and body["next_text"] == "after"
          and body["voice_settings"] == {"stability": 0.6,
                                         "similarity_boost": 0.75, "speed": 1.0}
          and body["pronunciation_dictionary_locators"][0]["version_id"] == "v",
          str(body))
    check("tts returns the bytes and the request-id header",
          audio_bytes == b"MP3" and request_id == "req-1")
    pls = ('<?xml version="1.0"?><lexicon xmlns="http://www.w3.org/2005/01/'
           'pronunciation-lexicon"><lexeme><grapheme>Gnostic</grapheme>'
           '<alias>noss tik</alias></lexeme><lexeme><grapheme>Abraxas'
           '</grapheme><phoneme>/əˈbræksəs/</phoneme></lexeme></lexicon>')
    rules = audio.parse_pls(pls)
    check("PLS parses alias and phoneme lexemes",
          rules == [{"string_to_replace": "Gnostic", "type": "alias",
                     "alias": "noss tik"},
                    {"string_to_replace": "Abraxas", "type": "phoneme",
                     "phoneme": "/əˈbræksəs/"}], str(rules))
    check("the alias is the respelling as written, whitespace-normalized",
          audio.alias_for(" uh-BRAK-suss ") == "uh-BRAK-suss"
          and audio.alias_for("Chitta  Darshana") == "Chitta Darshana")

    book = _book_copy()
    ws, _out = _workspace(book)
    manuscript, _db = _manuscript(ws)
    try:
        wanted = audio.desired_rules(manuscript, audio.load_config(book))
        check("every term is pushed as written and lowercased",
              "Gnostic" in wanted and "gnostic" in wanted
              and wanted["Gnostic"]["alias"] == "NOSS-tik", str(list(wanted)))
        log.clear()
        client = audio.ElevenLabs("k", opener=_opener(log, {
            "/pronunciation-dictionaries?": ({"pronunciation_dictionaries": [
                {"id": "D1", "name": "Scratch pronunciations",
                 "latest_version_id": "V1"}]}, {}),
            "/download": (pls.replace("noss tik", "old").encode(), {}),   # Gnostic stale, Abraxas a phoneme
        }))
        plan = audio.dictionary_plan(manuscript, client)
        # Remote: Gnostic → "old" (a stale alias), Abraxas as a PHONEME
        # rule where the table wants an alias — both are changes; every
        # lowercase variant and the other terms are adds; nothing is
        # remote-only because both remote terms are still in the table.
        check("the plan classifies add and change",
              not plan["create"] and "gnostic" in
              [r["string_to_replace"] for r in plan["add"]]
              and [r["string_to_replace"] for r in plan["change"]]
              == ["Abraxas", "Gnostic"] and plan["remove"] == []
              and plan["unchanged"] == 0,
              json.dumps({k: v for k, v in plan.items() if k != "remote"})[:800])
        client2 = audio.ElevenLabs("k", opener=_opener(log, {
            "/pronunciation-dictionaries?": ({"pronunciation_dictionaries": [
                {"id": "D1", "name": "Scratch pronunciations",
                 "latest_version_id": "V1"}]}, {}),
            "/download": (pls.replace("<phoneme>/əˈbræksəs/</phoneme>",
                                      "<alias>x</alias>")
                          .replace("Abraxas", "Zeus")
                          .replace("noss tik", "NOSS-tik").encode(), {}),
        }))
        plan2 = audio.dictionary_plan(manuscript, client2)
        check("a current remote rule is unchanged and a remote term missing "
              "from the table is remote-only",
              plan2["unchanged"] == 1 and plan2["remove"] == ["Zeus"]
              and plan2["change"] == [],
              json.dumps({k: v for k, v in plan2.items() if k != "remote"})[:600])
        lines = audio.describe_plan(plan)
        check("the plan reads as prose with one line per rule",
              lines[0].startswith("Dictionary 'Scratch pronunciations'")
              and any(l.startswith("  change  Gnostic") for l in lines), "\n".join(lines))
        check("a rule the table does not carry is listed for removal",
              any(l.startswith("  remove  Zeus") for l in audio.describe_plan(plan2)))
        log.clear()
        client = audio.ElevenLabs("k", opener=_opener(log, {
            "/remove-rules": ({"version_id": "V2"}, {}),
            "/add-rules": ({"version_id": "V3"}, {}),
        }))
        result = audio.dictionary_apply(plan, client)
        removed = [b for m, u, b in log if u.endswith("/remove-rules")]
        added = [b for m, u, b in log if u.endswith("/add-rules")]
        check("apply removes the changed readings before re-adding them",
              removed and removed[0]["rule_strings"] == ["Abraxas", "Gnostic"]
              and log[0][1].endswith("/remove-rules")
              and result["version_id"] == "V3" and result["changed"] == 2,
              str(log))
        removed2: list = []
        # Clear keeps the word listed without a reading and drops every
        # remote variant of its rule now; Remove drops the row too.
        clog: list = []
        cclient = audio.ElevenLabs("k", opener=_opener(clog, {
            "/pronunciation-dictionaries?": ({"pronunciation_dictionaries": [
                {"id": "D1", "name": "Scratch pronunciations",
                 "latest_version_id": "V1"}]}, {}),
            "/download": (pls.replace("noss tik", "NOSS-tik").encode(), {}),
            "/remove-rules": ({"version_id": "V7"}, {}),
        }))
        cleared = audio.clear_say(manuscript, "Gnostic", cclient)
        rows_after, _w = audio.pron.parse((book / audio.pron.FILENAME).read_text(encoding="utf-8"))
        gone = [b["rule_strings"] for _m, u, b in clog if u.endswith("/remove-rules")]
        check("clear keeps the row, blanks the reading, and removes the remote rules",
              cleared["cleared"] and cleared["removed_rule"]
              and audio.pron.lookup(rows_after)["gnostic"]["say"] == ""
              and gone and set(gone[0]) >= {"Gnostic"}, str((cleared, gone)))
        try:
            audio.clear_say(manuscript, "Nobody", cclient)
            check("clearing a word not in the table is refused", False)
        except audio.AudioError as err:
            check("clearing a word not in the table is refused by name", "Nobody" in str(err))
        # Put the reading back: the checks below count every rule.
        audio.settle_say(manuscript, "Gnostic", "NOSS-tik")
        client3 = audio.ElevenLabs("k", opener=_opener(removed2, {
            "/remove-rules": ({"version_id": "V4"}, {}),
            "/add-rules": ({"version_id": "V5"}, {}),
        }))
        done2 = audio.dictionary_apply(plan2, client3)
        gone = [b["rule_strings"] for _m, u, b in removed2 if u.endswith("/remove-rules")]
        check("push mirrors the table: a rule the table does not carry is removed "
              "(the append-only rule of 2026-09-03 reversed 2026-09-26)",
              gone == [["Zeus"]] and done2["removed"] == 1, str(removed2))
        check("apply adds every missing rule in one call",
              added and {r["string_to_replace"] for r in added[0]["rules"]}
              >= {"gnostic"} and "Gnostic" in
              {r["string_to_replace"] for r in added[0]["rules"]}, str(added))
        log.clear()
        client = audio.ElevenLabs("k", opener=_opener(log, {
            "/pronunciation-dictionaries?": ({"pronunciation_dictionaries": []}, {}),
            "/add-from-rules": ({"id": "D9", "version_id": "V9"}, {}),
        }))
        plan = audio.dictionary_plan(manuscript, client)
        result = audio.dictionary_apply(plan, client)
        check("a missing dictionary is created from every rule",
              plan["create"] and result["created"] and result["id"] == "D9"
              and log[-1][2]["name"] == "Scratch pronunciations"
              and len(log[-1][2]["rules"]) == len(wanted))
        log.clear()
        client = audio.ElevenLabs("k", opener=_opener(log, {
            "/pronunciation-dictionaries?": ({"pronunciation_dictionaries": [
                {"id": "D1", "name": "Scratch pronunciations",
                 "latest_version_id": "V7"}]}, {}),
        }))
        built = audio.build(manuscript, dictionary={
            "name": "Scratch pronunciations", "id": "D1", "versionId": "V7"})
        check("the export carries the dictionary locator by name",
              built["book"]["pronunciationDictionary"]["versionId"] == "V7")
    finally:
        shutil.rmtree(book, ignore_errors=True)
        shutil.rmtree(ws, ignore_errors=True)


def check_live_is_the_go_ahead() -> None:
    """Outbound and billed audio verbs preview by default and go ahead only
    with --live; no terminal answer stands in for it (metalm guidelines/cli.md)."""
    book = _book_copy()
    ws, _out = _workspace(book)
    log: list = []
    real_client = audio.ElevenLabs

    def fake_client(_key: str) -> audio.ElevenLabs:
        return real_client("k", opener=_opener(log, {
            "/pronunciation-dictionaries?": ({"pronunciation_dictionaries": []}, {}),
            "/add-from-rules": ({"id": "D9", "version_id": "V9"}, {}),
            "/text-to-speech/": (b"mp3-bytes", {"request-id": "R1"}),
        }))

    def no_question(_prompt: str = "") -> str:
        raise AssertionError("a preview must not ask a question")

    class Terminal(io.StringIO):
        def isatty(self) -> bool:
            return True

    def writes() -> list:
        return [entry for entry in log if entry[0] != "GET"]

    real = audio.ElevenLabs, audio.api_key, sys.stdin, builtins.input
    audio.ElevenLabs, audio.api_key = fake_client, lambda required=True: "k"
    sys.stdin, builtins.input = Terminal(), no_question
    base = ("-w", str(ws), "audio")
    audition = (*base, "audition", "--cast", "the_dead", "--text", "Hear this.")
    push = (*base, "dictionary", "push")
    try:
        for label, extra in (("by default", ()), ("with --dry-run", ("--dry-run",))):
            out, code = run_cli(*push, *extra)
            check(f"dictionary push {label} shows the plan and names --live",
                  code == 0 and "Nothing pushed" in out and "--live" in out
                  and "Dictionary" in out, out)
            check(f"dictionary push {label} changes nothing remote",
                  not writes(), str(log))
            out, code = run_cli(*audition, *extra)
            check(f"audition {label} states the cost and names --live",
                  code == 0 and "ElevenLabs characters" in out
                  and "Nothing rendered" in out and "--live" in out, out)
            check(f"audition {label} bills nothing", not writes(), str(log))
        for argv in (push, audition):
            log.clear()
            out, code = run_cli(*argv, "--live", "--dry-run")
            check(f"--live with --dry-run is a usage error on {argv[3]}",
                  code == 1 and "--live" in out and "--dry-run" in out
                  and not log, out)
        log.clear()
        out, code = run_cli(*push, "--live")
        check("dictionary push --live applies the plan",
              code == 0 and "(created)" in out
              and any(u.endswith("/add-from-rules") for _m, u, _b in writes()), out)
        log.clear()
        out, code = run_cli(*audition, "--live")
        check("audition --live renders",
              code == 0 and "the_dead:" in out
              and any("/text-to-speech/" in u for _m, u, _b in writes()), out)
    finally:
        audio.ElevenLabs, audio.api_key, sys.stdin, builtins.input = real
        shutil.rmtree(book, ignore_errors=True)
        shutil.rmtree(ws, ignore_errors=True)


def check_paid_verbs_spend_only_with_live() -> None:
    """`audio generate`, `retake` and `say` print the cost and render nothing
    until --live, on the CLI and through MCP; the same for the MCP audition
    and dictionary push (metalm guidelines/cli.md)."""
    from authorlm import generation as gen, mcp_server

    book = _book_copy()
    ws, _out = _workspace(book)
    manuscript, _db = _manuscript(ws)
    log: list = []
    real_client = audio.ElevenLabs

    def fake_client(_key: str) -> audio.ElevenLabs:
        return real_client("k", opener=_opener(log, {
            "/pronunciation-dictionaries?": ({"pronunciation_dictionaries": []}, {}),
            "/add-from-rules": ({"id": "D9", "version_id": "V9"}, {}),
            "/text-to-speech/": (b"mp3-bytes", {"request-id": "R1"}),
            "/user/subscription": ({"character_count": 5, "character_limit": 105}, {}),
        }))

    def renders() -> list:
        return [u for _m, u, _b in log if "/text-to-speech/" in u]

    real = audio.ElevenLabs, audio.api_key, mcp_server._WORKSPACE
    audio.ElevenLabs, audio.api_key = fake_client, lambda required=True: "k"
    mcp_server._WORKSPACE = str(ws)
    base = ("-w", str(ws), "audio")
    try:
        out, code = run_cli(*base, "export", "--offline")
        check("the paid-verb book exports", code == 0, out)
        root = audio.audio_dir(manuscript)
        loaded = gen.load_book(root)
        stem = gen.chapter_files(loaded)[0][0]
        chapter = gen.load_chapter(root, loaded, stem)
        para = str(gen.ordinal_of(chapter, gen.speech_of(chapter)[0]["id"]))
        generate = (*base, "generate", stem, "-p", para)
        retake = (*base, "retake", stem, "-p", para)
        say = (*base, "say", "Basilides", "--say", "buh-SIL-ih-deez,ba-SIL-i-deez",
               "--no-play")
        pron_file = book / "pronunciations.md"
        pron_before = pron_file.read_text(encoding="utf-8")
        for label, extra in (("by default", ()), ("with --dry-run", ("--dry-run",))):
            log.clear()
            out, code = run_cli(*generate, *extra)
            check(f"generate {label} states the cost and names --live",
                  code == 0 and "characters" in out and "Nothing rendered" in out
                  and "--live" in out, out)
            out, code = run_cli(*say, *extra)
            check(f"say {label} states the cost and names --live",
                  code == 0 and "ElevenLabs characters" in out and "2 clip(s)" in out
                  and "Nothing rendered" in out and "--live" in out, out)
            out, code = run_cli(*base, "say", "Basilides", "--say", "x", "--settle",
                                "--no-play", *extra)
            check(f"say --settle {label} settles nothing",
                  code == 0 and "nothing settled" in out
                  and pron_file.read_text(encoding="utf-8") == pron_before, out)
            check(f"generate and say {label} call ElevenLabs not at all",
                  not log, str(log))
            check(f"generate {label} leaves no take",
                  not gen.load_state(root, stem).get("generations"),
                  str(gen.load_state(root, stem))[:200])
        out, code = run_cli(*base, "say", "Basilides", "--say", "a,b", "--settle",
                            "--live", "--no-play")
        check("say --settle with two readings stops before any spend",
              code == 1 and "exactly one --say" in out and not log, out)
        for argv in (generate, retake, say):
            log.clear()
            out, code = run_cli(*argv, "--live", "--dry-run")
            check(f"--live with --dry-run is a usage error on {argv[3]}",
                  code == 1 and "--live" in out and "--dry-run" in out and not log, out)

        log.clear()
        out, code = run_cli(*generate, "--live")
        check("generate --live renders and reports the spend",
              code == 0 and len(renders()) == 1 and "spent" in out, out)
        log.clear()
        out, code = run_cli(*generate, "--live")
        check("generate --live skips a done paragraph and names retake --live",
              code == 0 and not renders() and "--live" in out and "retake" in out, out)
        for label, extra in (("by default", ()), ("with --dry-run", ("--dry-run",))):
            log.clear()
            out, code = run_cli(*retake, *extra)
            check(f"retake {label} states the cost and calls nothing",
                  code == 0 and "characters" in out and "Nothing re-rendered" in out
                  and "--live" in out and not log, out)
        out, code = run_cli(*retake, "--live")
        check("retake --live re-renders", code == 0 and len(renders()) == 1, out)
        log.clear()
        out, code = run_cli(*say, "--live")
        check("say --live renders each respelling",
              code == 0 and len(renders()) == 2, out)

        # MCP: the same shape, previewing unless live=True.
        log.clear()
        pre = mcp_server.say_term("Basilides", say=["x", "y"], settle="x",
                                  manuscript="Scratch")["result"]
        check("MCP say_term previews by default and states the cost",
              pre.get("preview") is True and pre.get("characters", 0) > 0
              and len(pre.get("clips", [])) == 2 and not log
              and pron_file.read_text(encoding="utf-8") == pron_before, str(pre)[:300])
        pre = mcp_server.audition_voices(["the_dead"], text="Hear this.",
                                         manuscript="Scratch")["result"]
        check("MCP audition_voices previews by default and states the cost",
              pre.get("preview") is True and pre.get("characters", 0) > 0 and not log,
              str(pre)[:300])
        pre = mcp_server.push_pronunciations(manuscript="Scratch")["result"]
        check("MCP push_pronunciations previews by default",
              pre.get("preview") is True and pre.get("applied") is False
              and not [e for e in log if e[0] != "GET"], str(pre)[:300])
        log.clear()
        done = mcp_server.say_term("Basilides", say=["x"], live=True,
                                   manuscript="Scratch")["result"]
        check("MCP say_term live=True renders", done.get("clips") and len(renders()) == 1,
              str(done)[:300])
        log.clear()
        done = mcp_server.audition_voices(["the_dead"], text="Hear this.", live=True,
                                          manuscript="Scratch")["result"]
        check("MCP audition_voices live=True renders",
              done.get("clips") and len(renders()) == 1, str(done)[:300])
        log.clear()
        done = mcp_server.push_pronunciations(live=True, manuscript="Scratch")["result"]
        check("MCP push_pronunciations live=True applies",
              done.get("applied") is True
              and any(u.endswith("/add-from-rules") for _m, u, _b in log), str(done)[:300])
    finally:
        audio.ElevenLabs, audio.api_key, mcp_server._WORKSPACE = real
        shutil.rmtree(book, ignore_errors=True)
        shutil.rmtree(ws, ignore_errors=True)


def check_live_is_rejected_where_it_means_nothing() -> None:
    """--live on an audio action that neither spends nor sends is a usage
    error and runs nothing, so a mistyped go-ahead cannot pass unnoticed."""
    from authorlm.cli import AUDIO_LIVE_ACTIONS, build_parser

    actions = next(a for a in build_parser()._subparsers._group_actions[0]
                   .choices["audio"]._actions if a.dest == "action").choices
    check("the paid and outbound audio actions are the five named",
          set(AUDIO_LIVE_ACTIONS) == {"audition", "dictionary", "generate",
                                      "retake", "say"}
          and set(AUDIO_LIVE_ACTIONS) <= set(actions), str(actions))
    book = _book_copy()
    ws, _out = _workspace(book)
    try:
        for action in sorted(set(actions) - set(AUDIO_LIVE_ACTIONS)):
            before = sorted(str(p) for p in book.rglob("*"))
            out, code = run_cli("-w", str(ws), "audio", action, "--live")
            check(f"audio {action} --live is a usage error",
                  code == 1 and "--live" in out and action in out, out)
            check(f"audio {action} --live runs nothing",
                  sorted(str(p) for p in book.rglob("*")) == before)
        for action in sorted(set(actions) - set(AUDIO_LIVE_ACTIONS)):
            before = sorted(str(p) for p in book.rglob("*"))
            out, code = run_cli("-w", str(ws), "audio", action, "--dry-run")
            check(f"audio {action} --dry-run is a usage error",
                  code == 1 and "--dry-run" in out and action in out, out)
            check(f"audio {action} --dry-run runs nothing",
                  sorted(str(p) for p in book.rglob("*")) == before)
    finally:
        shutil.rmtree(book, ignore_errors=True)
        shutil.rmtree(ws, ignore_errors=True)


def check_compiled_by_for_an_outside_callers_manuscript() -> None:
    """`audio init` seeds "Compiled by" credits for a manuscript an outside
    caller keeps (caller metadata under `callers` in the row, written by
    `api.set_caller_metadata`), and "Written by" for every other one, even
    one whose extraction switch is off (the owner's own books use it)."""
    def seed(name: str, caller: bool, extraction_off: bool = False) -> str:
        book = Path(tempfile.mkdtemp(prefix="authorlm-audio-credits-"))
        ws = Path(tempfile.mkdtemp(prefix="authorlm-audio-credits-ws-"))
        try:
            (book / "one.md").write_text("# One\n\nText.\n", encoding="utf-8")
            argv = ["-w", str(ws), "init", "--name", name, "--path", str(book),
                    "--author", "Chinmay Nagarkar"]
            if extraction_off:
                argv += ["--extraction", "off"]
            out, code = run_cli(*argv)
            assert code == 0, out
            if caller:
                db = api.open_db(str(ws))
                api.set_caller_metadata(db, api.get_manuscript(db, name),
                                        "ytlm", {"corpus": "cor-x"})
            out, code = run_cli("-w", str(ws), "-m", name, "audio", "init")
            assert code == 0, out
            return (book / "_audio" / "audiobook.toml").read_text(encoding="utf-8")
        finally:
            shutil.rmtree(book, ignore_errors=True)
            shutil.rmtree(ws, ignore_errors=True)

    corpus = seed("Corpus", caller=True, extraction_off=True)
    check("an outside caller's manuscript is seeded with Compiled by",
          'opening = "{title}. {subtitle}. Compiled by {author}. Narrated by '
          '{narrator}."' in corpus
          and 'closing = "This has been {title}, compiled by {author} and '
          'narrated by {narrator}.' in corpus
          and "ritten by {author}" not in corpus, corpus)
    check("only the two credit lines change",
          corpus.replace("Compiled by {author}", "Written by {author}")
          .replace("compiled by {author}", "written by {author}")
          == audio.DEFAULT_CONFIG_TEXT.replace(
              'dictionary = ""', 'dictionary = "Corpus"', 1))
    ws = Path(tempfile.mkdtemp(prefix="authorlm-audio-credits-legacy-"))
    try:
        out, code = run_cli("-w", str(ws), "init", "--name", "Old", "--path",
                            str(ws), "--author", "Chinmay Nagarkar")
        assert code == 0, out
        db = api.open_db(str(ws))
        old = api.get_manuscript(db, "Old")
        db.update("manuscripts", old["id"], {"metadata": json.dumps(
            {"ytlm": {"a": 1}, "gdocs": {}})})
        check("settings a caller kept at the top level, before `callers`, "
              "still mark its manuscript", api.outside_callers(db, old) == ["ytlm"])
        db.update("manuscripts", old["id"], {"metadata": json.dumps({"gdocs": {}})})
        check("a Doc mapping alone marks nothing", api.outside_callers(db, old) == [])
    finally:
        shutil.rmtree(ws, ignore_errors=True)
    own = seed("Own", caller=False, extraction_off=True)
    check("the owner's own book keeps Written by, extraction off or not",
          "Written by {author}" in own and "written by {author}" in own
          and "ompiled by" not in own, own)


def check_dictionary_by_default() -> None:
    """Every book that renders audio has a dictionary (ruling 2026-10-18):
    an empty `[tts].dictionary` means the manuscript's name, init seeds
    that name, and export creates the dictionary when the account lacks
    it, so the first render finds it in place."""
    book = _book_copy()
    ws, _out = _workspace(book)
    manuscript, db = _manuscript(ws)
    toml = book / "_audio" / "audiobook.toml"
    try:
        check("a named dictionary is used as named",
              audio.dictionary_name(manuscript) == "Scratch pronunciations")
        toml.write_text(toml.read_text(encoding="utf-8").replace(
            'dictionary = "Scratch pronunciations"', 'dictionary = ""'),
            encoding="utf-8")
        check("an empty [tts].dictionary means the manuscript's name",
              audio.dictionary_name(manuscript) == "Scratch")
        # init seeds the name into a fresh config.
        fresh = Path(tempfile.mkdtemp(prefix="authorlm-audio-init-"))
        try:
            seeded = audio.init({"name": "Two Returns", "path": str(fresh)})
            text = (fresh / "_audio" / "audiobook.toml").read_text(encoding="utf-8")
            check("init seeds [tts].dictionary with the manuscript's name",
                  'dictionary = "Two Returns"' in text and len(seeded["written"]) == 2,
                  text[text.find("[tts]"):text.find("[tts]") + 300])
            cfg = audio.load_config(fresh)
            check("the seeded name reads back", cfg["tts"]["dictionary"] == "Two Returns")
        finally:
            shutil.rmtree(fresh, ignore_errors=True)
        # Export creates the dictionary from the table when it is absent.
        log: list = []
        wanted = audio.desired_rules(manuscript, audio.load_config(book))
        client = audio.ElevenLabs("k", opener=_opener(log, {
            "/pronunciation-dictionaries?": ({"pronunciation_dictionaries": []}, {}),
            "/add-from-rules": ({"id": "D7", "version_id": "V7"}, {}),
        }))
        result = audio.export(db, manuscript, client=client)
        made = [b for m, u, b in log if u.endswith("/add-from-rules")]
        book_json = json.loads((book / "_audio" / "audiobook.json").read_text(encoding="utf-8"))
        check("export creates the missing dictionary from every table rule",
              len(made) == 1 and made[0]["name"] == "Scratch"
              and len(made[0]["rules"]) == len(wanted), str(log)[:400])
        check("the export carries the created dictionary's locator and says so",
              book_json["pronunciationDictionary"] == {"name": "Scratch", "id": "D7",
                                                       "versionId": "V7"}
              and any("created on ElevenLabs" in n for n in result["notes"])
              and not any("not on the ElevenLabs account" in w for w in result["warnings"]),
              str(result))
        log.clear()
        client2 = audio.ElevenLabs("k", opener=_opener(log, {
            "/pronunciation-dictionaries?": ({"pronunciation_dictionaries": [
                {"id": "D7", "name": "Scratch", "latest_version_id": "V8"}]}, {}),
        }))
        again = audio.export(db, manuscript, client=client2)
        check("an existing dictionary is resolved, not created again",
              not any(u.endswith("/add-from-rules") for _m, u, _b in log)
              and again["notes"] == [] and json.loads(
                  (book / "_audio" / "audiobook.json").read_text(encoding="utf-8"))
              ["pronunciationDictionary"]["versionId"] == "V8", str(log)[:300])
        # An empty table makes an empty dictionary (the API allows it).
        (book / audio.pron.FILENAME).unlink()
        log.clear()
        client3 = audio.ElevenLabs("k", opener=_opener(log, {
            "/pronunciation-dictionaries?": ({"pronunciation_dictionaries": []}, {}),
            "/add-from-rules": ({"id": "D0", "version_id": "V0"}, {}),
        }))
        made0 = audio.ensure_dictionary(manuscript, client3)
        check("a book without a table still gets its (empty) dictionary",
              made0["created"] and made0["rules"] == 0
              and log[-1][2] == {"name": "Scratch", "rules": []}, str(log)[-300:])
        # The locator path creates too, so a first render never refuses.
        log.clear()
        locators = audio.dictionary_locators(manuscript, client3)
        check("dictionary_locators creates the dictionary instead of refusing",
              locators == [{"pronunciation_dictionary_id": "D0", "version_id": "V0"}])
        # The workbench reports the effective name.
        from authorlm import workbench
        workbench.CLIENT_FACTORY = lambda: client2
        workbench._SESSIONS.clear()
        state = workbench.dispatch("state", {"manuscript": "Scratch"}, workspace=str(ws))
        check("the Pronunciations tab sees the book's dictionary without a key in audiobook.toml",
              state["dictionary"] == "Scratch", str(state)[:200])
        workbench.CLIENT_FACTORY = None
        workbench._SESSIONS.clear()
    finally:
        shutil.rmtree(book, ignore_errors=True)
        shutil.rmtree(ws, ignore_errors=True)


def check_say() -> None:
    book = _book_copy()
    ws, _out = _workspace(book)
    manuscript, _db = _manuscript(ws)
    try:
        check("sentence_around picks the sentence carrying the term",
              audio.sentence_around("Harken. Do ye recall Basilides? Mark well.",
                                    "basilides") == "Do ye recall Basilides?")
        check("substitute_alias replaces every whole-word occurrence, any case",
              audio.substitute_alias("Basilides and basilides, not Basilidesx",
                                     "Basilides", "buh sil ih deez")
              == "buh sil ih deez and buh sil ih deez, not Basilidesx")
        ctx = audio.say_contexts(manuscript, "Basilides")
        check("say_contexts finds the term in reading order with its voice",
              ctx and ctx[0]["file"] == "sermons.md" and ctx[0]["cast"] == "herdsman"
              and ctx[0]["voice"]["voice_id"] == "pNInz6obpgDQGcFmaJgB"
              and "Basilides" in ctx[0]["sentence"], str(ctx[:1]))
        ctx = audio.say_contexts(manuscript, "Gnostic")
        check("the [Voice:] override reaches the say voice",
              ctx and ctx[0]["voice"]["speed"] == 0.92, str(ctx[:1]))
        log: list = []
        client = audio.ElevenLabs("k", opener=_opener(log, {
            "/text-to-speech/": (b"MP3", {"request-id": "r"}),
        }))
        result = audio.say(manuscript, client, "Basilides",
                           says=["buh-SIL-ih-deez", "ba-SIL-i-deez"])
        bodies = [b for _m, _u, b in log]
        check("say renders one clip per respelling with the alias substituted "
              "inline, as written, and no locator",
              len(result["clips"]) == 2 and "buh-SIL-ih-deez" in bodies[0]["text"]
              and "ba-SIL-i-deez" in bodies[1]["text"]
              and "pronunciation_dictionary_locators" not in bodies[0]
              and "Basilides" not in bodies[0]["text"], str(bodies))
        check("say uses the section's own voice by default",
              log[0][1].startswith("https://api.elevenlabs.io/v1/text-to-speech/pNInz6obpgDQGcFmaJgB"),
              log[0][1])
        log.clear()
        audio.say(manuscript, client, "Basilides", cast_key="the_dead")
        check("--cast overrides the voice and the table's reading is the default",
              "3MTvEr8xCMCC2mL9ujrI" in log[0][1]
              and "buh-SIL-ih-deez" in log[0][2]["text"], str(log))
        log.clear()
        client2 = audio.ElevenLabs("k", opener=_opener(log, {
            "/pronunciation-dictionaries?": ({"pronunciation_dictionaries": [
                {"id": "D1", "name": "Scratch pronunciations",
                 "latest_version_id": "V1"}]}, {}),
            "/text-to-speech/": (b"MP3", {}),
        }))
        result = audio.say(manuscript, client2, "Basilides", use_dictionary=True)
        tts = [b for _m, u, b in log if "/text-to-speech/" in u][0]
        check("--dictionary renders the untouched sentence with the locator",
              "Basilides" in tts["text"]
              and tts["pronunciation_dictionary_locators"][0]["version_id"] == "V1",
              str(tts))
        try:
            audio.say(manuscript, client, "Zeus", says=["zoos"])
            check("an unspoken term refuses", False)
        except audio.AudioError as err:
            check("an unspoken term refuses by name", "'Zeus' is not spoken" in str(err))
        done = audio.settle_say(manuscript, "Basilides", "ba-SIL-i-deez")
        text = (book / "pronunciations.md").read_text(encoding="utf-8")
        rows, _w = audio.pron.parse(text)
        row = audio.pron.lookup(rows)["basilides"]
        check("settle rewrites only the term's row, keeping its note",
              not done["added"] and row["say"] == "ba-SIL-i-deez"
              and row["note"].startswith("Greek proper name") and len(rows) == 7,
              str(row))
        done = audio.settle_say(manuscript, "Zeus", "zoos", note="a god")
        rows, _w = audio.pron.parse((book / "pronunciations.md").read_text(encoding="utf-8"))
        check("settle adds a row for a new term", done["added"] and len(rows) == 8)
    finally:
        shutil.rmtree(book, ignore_errors=True)
        shutil.rmtree(ws, ignore_errors=True)


def check_reads_as_spelled() -> None:
    """A row whose reading is the word itself ("the voice reads it fine
    as spelled") is settled but carries no rule: no alias term -> term on
    push, no change to any section id, and the workbench marks it."""
    from authorlm import workbench
    check("reads_as_spelled: the word itself, whitespace-normalized, case exact",
          audio.reads_as_spelled("Basilides", " Basilides ")
          and not audio.reads_as_spelled("Basilides", "basilides")
          and not audio.reads_as_spelled("Basilides", "ba-SIL-i-deez")
          and not audio.reads_as_spelled("Basilides", ""))
    table = ("| term | say | note |\n|---|---|---|\n"
             "| Basilides | Basilides | heard the default |\n"
             "| Abraxas | uh-BRAK-suss |  |\n")
    rules = audio.pronunciation_rules(table)
    check("pronunciation_rules leaves a reads-as-spelled row out (section ids unchanged)",
          [r["term"] for r in rules] == ["Abraxas"], str(rules))
    book = _book_copy()
    ws, _out = _workspace(book)
    workbench.CLIENT_FACTORY = lambda: audio.ElevenLabs("k", opener=_opener([], {
        "/text-to-speech/": (b"MP3BYTES", {"request-id": "r"}),
        "/pronunciation-dictionaries?": ({"pronunciation_dictionaries": [
            {"id": "D1", "name": "Scratch pronunciations", "latest_version_id": "V1"}]}, {}),
        "/download": (b"<lexicon></lexicon>", {}),
    }))
    workbench._SESSIONS.clear()
    try:
        call = lambda m, **p: workbench.dispatch(m, {"manuscript": "Scratch", **p},
                                                 workspace=str(ws))
        ctx = call("contexts", term="Basilides")["contexts"][0]
        call("render", term="Basilides", say="", context=ctx, mode="default")
        call("save", rows=[{"term": "Basilides", "say": "Basilides", "note": ""}])
        row = next(t for t in call("state")["terms"] if t["term"] == "Basilides")
        check("a same-spelling row is settled (no star), flagged as_spelled, and tested by its default clip",
              row["say"] == "Basilides" and row["as_spelled"] and row["tested"], str(row))
        ms, _db = _manuscript(ws)
        desired = audio.desired_rules(ms, audio.load_config(Path(ms["path"])))
        check("desired_rules builds no alias for a reads-as-spelled row",
              "Basilides" not in desired and "basilides" not in desired, str(sorted(desired)))
        other = next(t for t in call("state")["terms"] if t["say"] and t["term"] != "Basilides")
        check("an ordinary respelling is not marked as spelled", not other["as_spelled"], str(other))
    finally:
        workbench.CLIENT_FACTORY = None
        workbench._SESSIONS.clear()
    from authorlm import audiobook as audiobook_page
    page = audiobook_page.app_html()
    check("the page labels the respelling mode 'read my respelling', never 'read as written'",
          "read my respelling" in page and "read as written" not in page)
    source = (Path(workbench.__file__).resolve().parents[1] / "web" / "audiobook" / "src"
              / "Workbench.tsx").read_text(encoding="utf-8")
    check("the find box searches every word, whatever list filter is ticked",
          "if (!q && (onlyUntested || onlyEmpty))" in source)
    check("the page offers a note's '· try' hint as a one-click button, never a prefill",
          "use try:" in page and "empty = as spelled" in page)


class _FakeDictionary:
    """An ElevenLabs that keeps its pronunciation rules, so a check can read
    what a save or a paid render left there."""

    def __init__(self, rules: dict[str, str]) -> None:
        self.rules, self.version, self.down, self.speech = dict(rules), 1, False, []

    def __call__(self, req, timeout=0):
        url = req.full_url
        body = json.loads(req.data.decode()) if req.data else {}
        if "/text-to-speech/" in url:
            self.speech.append(body)
            return _Resp(b"MP3-%d" % len(self.speech), {"request-id": "r"})
        if "/user/subscription" in url:
            return _Resp(b'{"character_count": 1, "character_limit": 9}', {})
        if self.down:
            raise urllib.error.URLError("no route")
        if "/download" in url:
            return _Resp(("<lexicon>" + "".join(
                f"<lexeme><grapheme>{t}</grapheme><alias>{a}</alias></lexeme>"
                for t, a in self.rules.items()) + "</lexicon>").encode(), {})
        if url.endswith("/remove-rules"):
            for t in body["rule_strings"]:
                self.rules.pop(t, None)
        elif url.endswith("/add-rules"):
            self.rules.update({r["string_to_replace"]: r["alias"] for r in body["rules"]})
        else:
            return _Resp(json.dumps({"pronunciation_dictionaries": [
                {"id": "D1", "name": "Scratch pronunciations",
                 "latest_version_id": f"V{self.version}"}]}).encode(), {})
        self.version += 1
        return _Resp(json.dumps({"version_id": f"V{self.version}"}).encode(), {})


def check_saved_reading_reaches_the_recording() -> None:
    """A word saved as spelled was still read by its old rule, because only
    Push took the rule off ElevenLabs (found 2026-12-04). Saving settles the
    word's rules at once, and a paid render settles them before it spends."""
    from authorlm import generation as gen
    from authorlm import workbench
    book = _book_copy()
    ws, _out = _workspace(book)
    root = book / "_audio"
    fake = _FakeDictionary({"Basilides": "old-one", "basilides": "old-one", "Zeus": "ZOOS"})
    client = audio.ElevenLabs("k", opener=fake)
    workbench.CLIENT_FACTORY = lambda: client
    workbench._SESSIONS.clear()
    try:
        call = lambda m, **p: workbench.dispatch(m, {"manuscript": "Scratch", **p},
                                                 workspace=str(ws))
        out = call("save", rows=[{"term": "Basilides", "say": "Basilides", "note": ""}])
        check("saving a word as spelled removes its old rule in both cases, and no other word's",
              fake.rules == {"Zeus": "ZOOS"} and not out["sync_error"]
              and sorted(out["synced"]["removed"]) == ["Basilides", "basilides"],
              str((fake.rules, out)))
        ctx = call("contexts", term="Basilides")["contexts"][0]
        call("render", term="Basilides", say="Basilides", context=ctx, mode="respelling")
        row = next(t for t in call("state")["terms"] if t["term"] == "Basilides")
        check("an as-spelled word heard as its own respelling is tested",
              row["as_spelled"] and row["tested"], str(row))
        call("save", rows=[{"term": "Basilides", "say": "ba-SIL", "note": ""}])
        check("saving a reading puts its rule there at once, and only its own",
              fake.rules == {"Zeus": "ZOOS", "Basilides": "ba-SIL", "basilides": "ba-SIL"},
              str(fake.rules))
        fake.down = True
        out = call("save", rows=[{"term": "Basilides", "say": "Basilides", "note": ""}])
        check("with ElevenLabs out of reach the row is saved all the same, and the answer says why",
              out["count"] == 1 and out["synced"] is None and out["sync_error"]
              and "| Basilides | Basilides |" in
              (book / audio.pron.FILENAME).read_text(encoding="utf-8"), str(out))

        # The paid render, with the rule still there from the failed save.
        manuscript, _db = _manuscript(ws)
        bj = root / "audiobook.json"
        data = json.loads(bj.read_text(encoding="utf-8"))
        data["pronunciationDictionary"] = {"name": "Scratch pronunciations",
                                           "id": "D1", "versionId": "V1"}
        bj.write_text(json.dumps(data), encoding="utf-8")
        spoken = len(fake.speech)
        try:
            gen.generate(manuscript, "kindness", spec="2", client=client)
            check("a render whose readings cannot be settled stops", False)
        except audio.AudioError:
            check("a render whose readings cannot be settled spends nothing",
                  len(fake.speech) == spoken)
        fake.down = False
        gen.generate(manuscript, "kindness", spec="2", client=client)
        check("a paid render settles the table's words first and sends that version",
              "Basilides" not in fake.rules and "basilides" not in fake.rules
              and fake.rules["Zeus"] == "ZOOS"
              and fake.speech[-1]["pronunciation_dictionary_locators"]
              == [{"pronunciation_dictionary_id": "D1", "version_id": f"V{fake.version}"}],
              str((fake.rules, fake.speech[-1])))

        # A retake writes the same file name; its address must be new.
        sid = gen.speech_of(gen.load_chapter(root, gen.load_book(root), "kindness"))[1]["id"]
        address = lambda: gen.take_url(root, "Scratch", "kindness", sid, gen.take_of(
            root, gen.load_state(root, "kindness"), sid, "mp3_44100_128"))
        first = address()
        check("a take keeps its address while it is the same recording", address() == first)
        gen.generate(manuscript, "kindness", spec="2", retake=True, client=client)
        check("a retake has a new address, so a player never replays the old recording",
              address() != first and address().startswith(f"/take/kindness/{sid}.mp3?m=Scratch&at="),
              address())
    finally:
        workbench.CLIENT_FACTORY = None
        workbench._SESSIONS.clear()
        shutil.rmtree(book, ignore_errors=True)
        shutil.rmtree(ws, ignore_errors=True)


def check_workbench() -> None:
    from authorlm import workbench

    book = _book_copy()
    ws, _out = _workspace(book)
    log: list = []
    workbench.CLIENT_FACTORY = lambda: audio.ElevenLabs("k", opener=_opener(log, {
        "/text-to-speech/": (b"MP3BYTES", {"request-id": "r"}),
        "/pronunciation-dictionaries?": ({"pronunciation_dictionaries": [
            {"id": "D1", "name": "Scratch pronunciations", "latest_version_id": "V1"}]}, {}),
        "/download": (b"<lexicon></lexicon>", {}),
        "/add-rules": ({"version_id": "V2"}, {}),
    }))
    workbench._SESSIONS.clear()

    def call(method, **params):
        return workbench.dispatch(method, {"manuscript": "Scratch", **params},
                                  workspace=str(ws))
    try:
        state = call("state")
        check("state lists the table's rows, the dictionary name and the cast",
              [t["term"] for t in state["terms"]][:2] == ["Abraxas", "Basilides"]
              and state["dictionary"] == "Scratch pronunciations"
              and set(state["cast"]) == {"narrator", "herdsman", "the_dead"}, str(state)[:400])
        ctx = call("contexts", term="Basilides")
        check("contexts give one sentence per voice that says the word",
              [c["cast"] for c in ctx["contexts"]] == ["herdsman"]
              and ctx["say"] == "buh-SIL-ih-deez", str(ctx)[:300])
        clip = call("render", term="Basilides", say="ba-SIL-i-deez",
                    context=ctx["contexts"][0], mode="respelling")
        check("render substitutes the respelling as written in that voice and returns the audio",
              "ba-SIL-i-deez" in clip["spoken"] and clip["alias"] == "ba-SIL-i-deez"
              and clip["mode"] == "respelling"
              and "pNInz6obpgDQGcFmaJgB" in log[-1][1]
              and clip["audio_base64"] == "TVAzQllURVM=", str(clip)[:300])
        try:
            call("render", term="Basilides", say="", context=ctx["contexts"][0])
            check("render without a respelling refuses", False)
        except ValueError as err:
            check("render without a respelling refuses by name", "respelling" in str(err))
        try:
            call("render", term="Basilides", say="x", context=ctx["contexts"][0], mode="loud")
            check("an unknown render mode refuses", False)
        except ValueError as err:
            check("an unknown render mode refuses by name", "loud" in str(err))
        plain = call("render", term="Basilides", say="ignored", context=ctx["contexts"][0], mode="default")
        tts = [b for _m, u, b in log if "/text-to-speech/" in u][-1]
        check("render in default mode sends the untouched sentence with no locator and no alias",
              plain["spoken"] == ctx["contexts"][0]["sentence"] and plain["alias"] == ""
              and plain["mode"] == "default"
              and not tts.get("pronunciation_dictionary_locators"), str(tts)[:300])
        call("render", term="Basilides", say="", context=ctx["contexts"][0], mode="dictionary")
        tts = [b for _m, u, b in log if "/text-to-speech/" in u][-1]
        check("render via the pushed dictionary with an empty box sends the untouched "
              "sentence with the locator",
              "Basilides" in tts["text"]
              and tts["pronunciation_dictionary_locators"][0]["version_id"] == "V1", str(tts)[:300])
        both = call("render", term="Basilides", say="ba-SIL-i-deez",
                    context=ctx["contexts"][0], mode="dictionary")
        tts = [b for _m, u, b in log if "/text-to-speech/" in u][-1]
        check("with a respelling in the box, dictionary mode substitutes the word AND "
              "attaches the dictionary for the rest (2026-09-26)",
              "ba-SIL-i-deez" in tts["text"] and "Basilides" not in tts["text"]
              and tts["pronunciation_dictionary_locators"][0]["version_id"] == "V1"
              and both["say"] == "ba-SIL-i-deez" and both["mode"] == "dictionary", str(tts)[:300])
        short = call("render", term="Basilides", say="ba-SIL-i-deez",
                     context={**ctx["contexts"][0], "sentence": "  Basilides   spoke. "}, mode="respelling")
        check("render reads the edited sentence, whitespace-normalized, with the alias substituted",
              short["spoken"] == "ba-SIL-i-deez spoke." and short["sentence"] == "Basilides spoke."
              and short["chars"] == len("ba-SIL-i-deez spoke."), str(short)[:200])
        try:
            call("render", term="Basilides", say="x", context={**ctx["contexts"][0], "sentence": "Nobody spoke."})
            check("render with a sentence that lost the word refuses", False)
        except ValueError as err:
            check("render with a sentence that lost the word refuses by name", "Basilides" in str(err))
        again = call("contexts", term="Basilides")
        recs = again["clips"]
        keys = {(r["mode"], r["say"], r["sentence"]): r["key"] for r in recs}
        check("contexts lists every clip rendered for the word, keyed by what produced it, without audio",
              len(recs) == 5 and len(set(r["key"] for r in recs)) == 5
              and all("audio_base64" not in r for r in recs)
              and ("respelling", "ba-SIL-i-deez", "Basilides spoke.") in keys
              and ("default", "", ctx["contexts"][0]["sentence"]) in keys
              and ("dictionary", "", ctx["contexts"][0]["sentence"]) in keys
              and ("dictionary", "ba-SIL-i-deez", ctx["contexts"][0]["sentence"]) in keys, str(keys))
        k = keys[("respelling", "ba-SIL-i-deez", "Basilides spoke.")]
        one = call("clip", key=k)
        check("clip fetches one take by key with its audio",
              one["key"] == k and one["audio_base64"] == "TVAzQllURVM=" and one["cast"] == "herdsman", str(one)[:200])
        retake = call("render", term="Basilides", say=" ba-SIL-i-deez ",
                      context={**ctx["contexts"][0], "sentence": "Basilides spoke."}, mode="respelling")
        check("the same alias and sentence is the same key — a re-take replaces the take, never a sixth record",
              retake["key"] == k and len(call("contexts", term="Basilides")["clips"]) == 5, retake["key"])
        other = call("render", term="Basilides", say="BASS-il-ides",
                     context={**ctx["contexts"][0], "sentence": "Basilides spoke."}, mode="respelling")
        check("a different alias is a different key and a sixth record",
              other["key"] != k and len(call("contexts", term="Basilides")["clips"]) == 6)
        try:
            call("clip", key="nope")
            check("an unknown clip key refuses", False)
        except LookupError as err:
            check("an unknown clip key refuses by name", "nope" in str(err))
        check("the clip index lives beside the clips",
              (book / "_audio" / "auditions" / "say" / "workbench-clips.json").exists())
        saved = call("save", rows=[{"term": "Basilides", "say": "ba-SIL-i-deez", "note": ""},
                                   {"term": "Zeus", "say": "zoos", "note": "a god"}])
        rows, _w = audio.pron.parse((book / "pronunciations.md").read_text(encoding="utf-8"))
        by = audio.pron.lookup(rows)
        check("save writes the changed row and the new row into pronunciations.md",
              saved["count"] == 2 and by["basilides"]["say"] == "ba-SIL-i-deez"
              and by["zeus"]["say"] == "zoos" and len(rows) == 8, str(saved))
        check("state reflects the saved rows", "Zeus" in [t["term"] for t in call("state")["terms"]])
        by_term = {t["term"]: t for t in call("state")["terms"]}
        check("a row is tested only when a clip exists for its CURRENT reading",
              by_term["Basilides"]["tested"] is True        # ba-SIL-i-deez was rendered above
              and by_term["Zeus"]["tested"] is False        # saved, never rendered
              and by_term["Abraxas"]["tested"] is False, str({k: v["tested"] for k, v in by_term.items()}))
        blank = call("save", rows=[{"term": "Sophia", "say": "", "note": ""},
                                   {"term": "Basilides", "say": "", "note": ""}])
        rows, _w = audio.pron.parse((book / "pronunciations.md").read_text(encoding="utf-8"))
        by = audio.pron.lookup(rows)
        check("save lands a new word with no reading yet and never blanks an existing row",
              blank["count"] == 1 and blank["skipped"] == ["Basilides"]
              and by["sophia"]["say"] == "" and by["basilides"]["say"] == "ba-SIL-i-deez"
              and len(rows) == 9, str(blank))
        pushed = call("push")
        check("push applies the plan and reports the version",
              pushed["applied"] and pushed["version_id"] == "V2"
              and any("Zeus" in l or "zeus" in l for l in pushed["plan"]), str(pushed)[:400])
        s = call("suggest", term="Zeus")
        check("suggest without an LLM says so instead of guessing",
              s["say"] is None and "LLM" in s["reason"], str(s))
        check("an unspoken word has no contexts", call("contexts", term="Nobody")["contexts"] == [])
        try:
            call("dance")
            check("an unknown method refuses", False)
        except ValueError as err:
            check("an unknown method refuses by name", "dance" in str(err))
        # Remove: the author's verdict that the voice's default is better.
        # A fresh client whose dictionary carries Zeus — the row goes, and
        # so does exactly that one remote rule; a row with no remote rule
        # goes alone; a term that is not a row is refused by name.
        log2: list = []
        workbench.CLIENT_FACTORY = lambda: audio.ElevenLabs("k", opener=_opener(log2, {
            "/pronunciation-dictionaries?": ({"pronunciation_dictionaries": [
                {"id": "D1", "name": "Scratch pronunciations", "latest_version_id": "V2"}]}, {}),
            "/download": (b"<lexicon><lexeme><grapheme>Zeus</grapheme><alias>zoos</alias></lexeme></lexicon>", {}),
            "/remove-rules": ({"version_id": "V3"}, {}),
        }))
        workbench._SESSIONS.clear()
        gone = call("remove", term="Zeus")
        rows, _w = audio.pron.parse((book / "pronunciations.md").read_text(encoding="utf-8"))
        removal = [b for _m, u, b in log2 if "/remove-rules" in u]
        check("remove drops the row from pronunciations.md and that one rule from ElevenLabs",
              gone["removed_row"] and gone["removed_rule"] and gone["version_id"] == "V3"
              and "zeus" not in audio.pron.lookup(rows) and len(rows) == 8
              and removal and removal[-1]["rule_strings"] == ["Zeus"], str(gone) + str(removal))
        gone = call("remove", term="Abraxas")
        rows, _w = audio.pron.parse((book / "pronunciations.md").read_text(encoding="utf-8"))
        check("remove of a row with no remote rule drops the row alone and says so",
              gone["removed_row"] and not gone["removed_rule"] and gone["version_id"] is None
              and "abraxas" not in audio.pron.lookup(rows) and len(rows) == 7
              and len([b for _m, u, b in log2 if "/remove-rules" in u]) == 1, str(gone))
        check("state no longer lists the removed rows",
              not {"Zeus", "Abraxas"} & {t["term"] for t in call("state")["terms"]})
        try:
            call("remove", term="Nobody")
            check("remove of a term that is not a row refuses", False)
        except LookupError as err:
            check("remove of a term that is not a row refuses by name", "Nobody" in str(err))
        text = (book / "pronunciations.md").read_text(encoding="utf-8")
        check("remove rewrote no other line",
              "Basilides" in text and text.count("\n") >= 6 and "| Zeus" not in text)
        check("the served page is the built page",
              "Pronunciation Workbench" in workbench.app_html()[:2000]
              or "workbench" in workbench.app_html().lower())
        # The one road: `authorlm workbench -m Scratch` → GET / is the
        # page, POST /api/workbench is dispatch with the server's
        # manuscript filled in, and a refusal is a 400 with the reason.
        import http.server, threading, urllib.request, urllib.error, json as _json
        from authorlm import workbench_server
        server = http.server.HTTPServer(
            ("127.0.0.1", 0), workbench_server.make_handler(str(ws), "Scratch"))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_port}"

        def post(method, **params):
            req = urllib.request.Request(
                f"{base}/api/workbench",
                data=_json.dumps({"method": method, "params": params}).encode(),
                headers={"Content-Type": "application/json"}, method="POST")
            try:
                with urllib.request.urlopen(req) as resp:
                    return resp.status, _json.loads(resp.read())
            except urllib.error.HTTPError as err:
                return err.code, _json.loads(err.read())
        try:
            with urllib.request.urlopen(f"{base}/") as resp:
                page = resp.read().decode("utf-8")
            check("the local server serves the built page at /",
                  resp.status == 200 and "/api/workbench" in page)
            status, body = post("state")
            check("POST /api/workbench answers with the envelope and the server's manuscript",
                  status == 200 and body["ok"] and body["result"]["manuscript"] == "Scratch"
                  and "Basilides" in [t["term"] for t in body["result"]["terms"]], str(body)[:300])
            status, body = post("dance")
            check("a refused method is a 400 that names the reason",
                  status == 400 and body["ok"] is False and "dance" in body["error"], str(body))
        finally:
            server.shutdown()
            server.server_close()
    finally:
        workbench.CLIENT_FACTORY = None
        workbench._SESSIONS.clear()
        shutil.rmtree(book, ignore_errors=True)
        shutil.rmtree(ws, ignore_errors=True)


def check_audiostation_launch() -> None:
    book = _book_copy()
    ws, _out = _workspace(book)
    manuscript, _db = _manuscript(ws)
    fake = Path(tempfile.mkdtemp(prefix="authorlm-audiostation-"))
    try:
        try:
            audio.audiostation_launch(manuscript, env={}, root=fake)
            check("no app and no package.json refuses by name", False)
        except audio.AudioError as err:
            check("no app and no package.json refuses by name",
                  "no audiostation found" in str(err), str(err))
        (fake / "package.json").write_text("{}", encoding="utf-8")
        launch = audio.audiostation_launch(manuscript, env={}, root=fake)
        check("with only the source, the dev server is the fallback",
              launch["mode"] == "dev" and launch["argv"][:3] == ["npx", "tauri", "dev"]
              and launch["argv"][-1].endswith("_audio") and launch["cwd"] == str(fake),
              str(launch))
        binary = fake / "src-tauri" / "target" / "debug" / "audiostation"
        binary.parent.mkdir(parents=True)
        binary.write_bytes(b"#!/bin/sh\n")
        launch = audio.audiostation_launch(manuscript, env={}, root=fake)
        check("a debug binary beats the dev server",
              launch["mode"] == "binary" and launch["argv"] == [str(binary), launch["dir"]],
              str(launch))
        app = fake / "src-tauri" / "target" / "debug" / "bundle" / "macos" / "audiostation.app"
        app.mkdir(parents=True)
        launch = audio.audiostation_launch(manuscript, env={}, root=fake)
        check("a .app bundle beats the binary and opens with --args",
              launch["mode"] == "bundle" and launch["argv"][:2] == ["open", "-a"]
              and launch["argv"][2] == str(app) and launch["argv"][3:] == ["--args", launch["dir"]],
              str(launch))
        override = fake / "elsewhere.app"
        override.mkdir()
        launch = audio.audiostation_launch(manuscript, env={audio.APP_ENV: str(override)},
                                           root=fake)
        check("AUDIOSTATION_APP overrides everything",
              launch["argv"][2] == str(override), str(launch))
        (book / "_audio" / "audiobook.json").unlink()
        try:
            audio.audiostation_launch(manuscript, env={}, root=fake)
            check("an unexported manuscript refuses", False)
        except audio.AudioError as err:
            check("an unexported manuscript refuses and names the verb",
                  "audio export" in str(err), str(err))
        out, code = run_cli("-w", str(ws), "audiostation", "--dry-run")
        check("the CLI's dry run names the missing export", code == 1
              and "audio export" in out, out)
    finally:
        shutil.rmtree(fake, ignore_errors=True)
        shutil.rmtree(book, ignore_errors=True)
        shutil.rmtree(ws, ignore_errors=True)


def check_casting_filter_block() -> None:
    meta, body = filters.parse_front_matter(
        "---\nclass = \"sequential\"\ncast = true\n---\n# Casting\nwho speaks")
    check("a filter may declare cast = true", meta["cast"] is True)
    try:
        filters.parse_front_matter("---\nclass = \"sequential\"\ncast = \"yes\"\n---\nx")
        check("cast must be a boolean", False)
    except filters.FilterError as err:
        check("cast must be a boolean, refused by name", "`cast` is a boolean"
              in str(err))
    block = filtering.cast_block(audio.SEED_CAST)
    check("the CAST block lists keys and notes, never voice ids",
          block == "- narrator — The default for every essay and heading"
          and "pNIn" not in block, block)
    check("an empty cast renders as an absence, not an error",
          "no cast rows yet" in filtering.cast_block(""))


def _mp3(path: Path, secs: float = 0.2) -> None:
    """A real, tiny mp3 — ffmpeg concat refuses fake bytes."""
    import subprocess

    from authorlm.generation import find_tool
    subprocess.run([find_tool("ffmpeg"), "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                    "sine=frequency=440:sample_rate=44100", "-t",
                    str(secs), "-c:a", "libmp3lame", "-q:a", "9", str(path)],
                   check=True)


def check_generation_plan() -> None:
    """`generation.plan` is the cost gate: generate never re-pays a done
    id, retake always does, and --remaining only names what lacks a take.
    `check_generation` exercises these only through `generate()`; a
    regression in the skip/retake split would still spend characters
    before any render assertion fired."""
    from authorlm import generation as gen

    book = _book_copy()
    root = book / "_audio"
    try:
        loaded = gen.load_book(root)
        chapter = gen.load_chapter(root, loaded, "kindness")
        speech = list(gen.speech_of(chapter))
        ids = [s["id"] for s in speech]
        quality = loaded["quality"]

        try:
            gen.plan(root, loaded, chapter, None, False, False)
            check("plan declines when neither -p nor --remaining is set", False)
        except audio.AudioError as err:
            check("plan declines when neither -p nor --remaining is set",
                  "name paragraphs" in str(err) and "--remaining" in str(err),
                  str(err))

        cold = gen.plan(root, loaded, chapter, None, True, False)
        check("--remaining with no takes plans every speech id",
              cold["ids"] == ids and cold["skipped"] == []
              and cold["quality"] == quality
              and cold["characters"] == sum(len(s["text"]) for s in speech),
              str(cold))

        # Seed a real take for ¶2 so take_of sees it as done.
        done = ids[1]
        rel = f"audio/{done}.{quality}.mp3"
        (root / "audio").mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(b"TAKE")
        state = gen.load_state(root, "kindness")
        state["sections"][done] = {
            "audioFiles": {quality: rel},
            "requestId": "req-plan",
            "generatedAt": "2026-10-04T00:00:00Z",
            "madeFrom": gen.made_from(speech[1]),
        }
        gen.save_state(root, "kindness", state)

        rem = gen.plan(root, loaded, chapter, None, True, False)
        check("--remaining skips a seeded take and counts only the rest",
              rem["ids"] == [ids[0], ids[2], ids[3]]
              and rem["skipped"] == []
              and rem["characters"] == sum(len(speech[i]["text"])
                                           for i in (0, 2, 3)),
              str(rem))

        named = gen.plan(root, loaded, chapter, "2-3", False, False)
        check("generate -p skips a done id and lists it in skipped",
              named["ids"] == [ids[2]] and named["skipped"] == [ids[1]]
              and named["characters"] == len(speech[2]["text"]),
              str(named))

        retake = gen.plan(root, loaded, chapter, "2-3", False, True)
        check("retake -p re-includes a done id and never skips",
              retake["ids"] == [ids[1], ids[2]] and retake["skipped"] == []
              and retake["characters"] == (len(speech[1]["text"])
                                           + len(speech[2]["text"])),
              str(retake))

        # A state entry without the file on disk is not a take — plan must
        # still treat the id as remaining (otherwise --remaining under-pays
        # and the author never learns the mp3 is gone).
        (root / rel).unlink()
        ghost = gen.plan(root, loaded, chapter, None, True, False)
        check("a state row whose take file is missing still counts as remaining",
              done in ghost["ids"] and ghost["skipped"] == [],
              str(ghost))
    finally:
        shutil.rmtree(book, ignore_errors=True)
def check_build_request() -> None:
    """`generation.build_request` — the compose seam that turns neighbours
    + recent request ids + the pronunciation dictionary into one ElevenLabs
    payload (pipeline §8). Pure; no disk, no network.

    Open coverage PRs pin neighbours / recent_request_id / flags_from_state
    (#126) and filename/diff helpers (#124). This covers the remaining
    stitchable / eleven_v3 / locators wiring those helpers feed."""
    from datetime import datetime, timezone

    from authorlm import generation as gen
    from authorlm.audio import AudioError

    now = datetime(2026, 10, 3, 12, 0, 0, tzinfo=timezone.utc)
    recent = "2026-10-03T11:00:00Z"   # 1h inside STITCH_WINDOW_SECS
    stale = "2026-10-03T09:00:00Z"    # 3h outside

    def speech(sid: str, text: str, model: str = "eleven_multilingual_v2",
               voice: str = "voice-a") -> dict:
        return {"id": sid, "type": "speech", "text": text, "voiceId": voice, "cast": "narrator",
                "model": model, "stability": 0.5, "similarity": 0.75,
                "speed": 1.0, "pronunciations": []}

    chapter = {"stem": "seam", "sections": [
        speech("p1", "First paragraph."),
        {"id": "sil", "type": "silence", "durationSecs": 0.4},
        speech("p2", "Middle paragraph."),
        speech("p3", "Other voice.", voice="voice-b"),
        speech("p4", "Last paragraph."),
    ]}
    book = {"pronunciationDictionary": {"id": "dict-1", "versionId": "ver-7"}}
    state = {"sections": {
        "p1": {"requestId": "req-p1", "generatedAt": recent},
        "p4": {"requestId": "req-p4", "generatedAt": stale},
    }}

    mid = gen.build_request(book, chapter, state, "p2", now=now)
    check("build_request carries same-voice neighbour text across silence",
          mid["previous_text"] == "First paragraph.", str(mid["previous_text"]))
    headed = {"stem": "h", "sections": [
        {**speech("h1", "Preface"), "kind": "heading"}, speech("b1", "Seven more."),
        {**speech("h2", "Who speaks?"), "kind": "heading"}, speech("b2", "The Dead.")]}
    check("a heading sent as context is closed with a full stop, so the "
          "paragraph's first word is not read as part of it",
          gen.build_request(book, headed, {"sections": {}}, "b1", now=now)["previous_text"] == "Preface."
          and gen.build_request(book, headed, {"sections": {}}, "b2", now=now)["previous_text"] == "Who speaks?"
          and gen.build_request(book, headed, {"sections": {}}, "h2", now=now)["previous_text"] == "Seven more.")
    check("build_request never sends next_text (it left blips after the last word)",
          "next_text" not in mid and mid["speech"]["id"] == "p2", str(sorted(mid)))
    check("build_request keeps a recent previous request id when stitchable",
          mid["previous_request_ids"] == ["req-p1"]
          and mid["next_request_ids"] == [],
          str({"prev": mid["previous_request_ids"],
               "next": mid["next_request_ids"]}))
    check("build_request drops a neighbour request id outside the stitch window",
          mid["next_request_ids"] == [])
    check("build_request attaches pronunciation dictionary locators",
          mid["locators"] == [{"pronunciation_dictionary_id": "dict-1",
                               "version_id": "ver-7"}],
          str(mid["locators"]))
    check("build_request packs voice params from the speech section",
          mid["voice"] == {"voice_id": "voice-a",
                           "model": "eleven_multilingual_v2",
                           "stability": 0.5, "similarity": 0.75,
                           "speed": 1.0},
          str(mid["voice"]))

    # eleven_v3: ElevenLabs does not accept previous/next_request_ids on this model
    # family. Neighbour TEXT still rides along; only the ids must clear.
    v3_chapter = {"stem": "v3", "sections": [
        speech("a", "Before.", model="eleven_v3"),
        speech("b", "Target.", model="eleven_v3"),
        speech("c", "After.", model="eleven_v3"),
    ]}
    v3_state = {"sections": {
        "a": {"requestId": "req-a", "generatedAt": recent},
        "c": {"requestId": "req-c", "generatedAt": recent},
    }}
    v3 = gen.build_request(book, v3_chapter, v3_state, "b", now=now)
    check("build_request keeps previous text on eleven_v3",
          v3["previous_text"] == "Before." and "next_text" not in v3)
    check("build_request clears request ids on eleven_v3 (not stitchable)",
          v3["previous_request_ids"] == [] and v3["next_request_ids"] == [],
          str({"prev": v3["previous_request_ids"],
               "next": v3["next_request_ids"]}))

    bare = gen.build_request({"pronunciationDictionary": {}}, chapter,
                             {"sections": {}}, "p1", now=now)
    check("build_request omits locators when the dictionary has no ids",
          bare["locators"] == [] and bare["previous_text"] is None
          and bare["previous_request_ids"] == [],
          str(bare["locators"]))

    try:
        gen.build_request(book, chapter, state, "sil", now=now)
        check("build_request declines a non-speech section", False)
    except AudioError as err:
        check("build_request declines a non-speech section by name",
              "not speech" in str(err), str(err))
    try:
        gen.build_request(book, chapter, state, "missing", now=now)
        check("build_request declines a missing section", False)
    except AudioError as err:
        check("build_request declines a missing section by name",
              "missing" in str(err) or "not speech" in str(err), str(err))
def check_generation_continuity() -> None:
    """neighbours / recent_request_id / flags_from_state — stitch continuity.

    Exercised only indirectly inside check_generation's TTS board. Wrong
    neighbours put the wrong previous/next text on a call; a stale
    request id across the stitch window breaks ElevenLabs continuity;
    flags_from_state is how the status board names moved parameters when
    a paragraph has no take of its own."""
    from datetime import datetime, timedelta, timezone

    from authorlm import generation as gen

    narr = "voice-narrator"
    guest = "voice-guest"
    sections = [
        {"id": "h1", "type": "heading", "text": "Title"},
        {"id": "n1", "type": "speech", "voiceId": narr, "text": "One.",
         "model": "eleven_turbo_v2_5", "stability": 0.5, "similarity": 0.75,
         "speed": 1.0, "cast": "Narrator", "pronunciations": []},
        {"id": "sil", "type": "silence"},
        {"id": "g1", "type": "speech", "voiceId": guest, "text": "Aside.",
         "model": "eleven_turbo_v2_5", "stability": 0.5, "similarity": 0.75,
         "speed": 1.0, "cast": "Guest", "pronunciations": []},
        {"id": "n2", "type": "speech", "voiceId": narr, "text": "Two.",
         "model": "eleven_turbo_v2_5", "stability": 0.5, "similarity": 0.75,
         "speed": 1.0, "cast": "Narrator", "pronunciations": []},
        {"id": "n3", "type": "speech", "voiceId": narr, "text": "Three.",
         "model": "eleven_turbo_v2_5", "stability": 0.5, "similarity": 0.75,
         "speed": 1.0, "cast": "Narrator", "pronunciations": []},
    ]
    chapter = {"sections": sections}
    prev, nxt = gen.neighbours(chapter, "n2")
    check("neighbours skip silence and other voices, same-voice only",
          prev is not None and nxt is not None
          and prev["id"] == "n1" and nxt["id"] == "n3",
          f"prev={prev and prev.get('id')} nxt={nxt and nxt.get('id')}")
    check("neighbours at the edge return None on the open side",
          gen.neighbours(chapter, "n1") == (None, sections[4])
          and gen.neighbours(chapter, "n3")[0]["id"] == "n2"
          and gen.neighbours(chapter, "n3")[1] is None)
    check("neighbours decline a missing id and a non-speech section",
          gen.neighbours(chapter, "missing") == (None, None)
          and gen.neighbours(chapter, "sil") == (None, None)
          and gen.neighbours(chapter, "h1") == (None, None))

    now = datetime(2026, 9, 15, 12, 0, 0, tzinfo=timezone.utc)
    recent = {"requestId": "req-recent",
              "generatedAt": "2026-09-15T11:00:00Z"}
    stale = {"requestId": "req-stale",
             "generatedAt": "2026-09-15T09:00:00Z"}  # 3h > 2h window
    check("recent_request_id returns the id inside the stitch window",
          gen.recent_request_id(recent, now) == "req-recent")
    check("recent_request_id drops ids outside the stitch window",
          gen.recent_request_id(stale, now) is None)
    check("recent_request_id declines missing fields and bad timestamps",
          gen.recent_request_id(None, now) is None
          and gen.recent_request_id({}, now) is None
          and gen.recent_request_id({"requestId": "x"}, now) is None
          and gen.recent_request_id(
              {"requestId": "x", "generatedAt": "not-a-date"}, now) is None)
    iso = {"requestId": "req-iso",
           "generatedAt": "2026-09-15T11:30:00+00:00"}
    check("recent_request_id accepts ISO-8601 with an offset",
          gen.recent_request_id(iso, now) == "req-iso")
    # Exactly at the window boundary is NOT recent (<, not <=).
    edge_at = (now.replace(tzinfo=None)
               - timedelta(seconds=gen.STITCH_WINDOW_SECS))
    edge = {"requestId": "req-edge",
            "generatedAt": edge_at.strftime("%Y-%m-%dT%H:%M:%SZ")}
    check("recent_request_id treats the window boundary as expired",
          gen.recent_request_id(edge, now) is None)

    # flags_from_state: a section with no take pairs to the newest other
    # entry whose madeFrom text matches, and names what moved.
    root = Path(tempfile.mkdtemp(prefix="authorlm-flags-"))
    try:
        sid_live = "a" * 32
        sid_old = "b" * 32
        sid_done = "c" * 32
        speech_live = {
            "id": sid_live, "type": "speech", "text": "Same words here.",
            "voiceId": narr, "model": "eleven_turbo_v2_5",
            "stability": 0.5, "similarity": 0.75, "speed": 1.1,
            "cast": "Narrator", "pronunciations": [],
        }
        speech_done = {
            "id": sid_done, "type": "speech", "text": "Already rendered.",
            "voiceId": narr, "model": "eleven_turbo_v2_5",
            "stability": 0.5, "similarity": 0.75, "speed": 1.0,
            "cast": "Narrator", "pronunciations": [],
        }
        ch = {"sections": [speech_live, speech_done]}
        audio_rel = f"audio/{sid_done}.mp3"
        (root / "audio").mkdir(parents=True)
        (root / audio_rel).write_bytes(b"MP3")
        state = {"sections": {
            sid_old: {
                "generatedAt": "2026-09-01T10:00:00Z",
                "madeFrom": {
                    "text": "Same words here.", "cast": "Narrator",
                    "voiceId": narr, "model": "eleven_turbo_v2_5",
                    "stability": 0.5, "similarity": 0.75, "speed": 1.0,
                    "pronunciations": [],
                },
            },
            sid_done: {
                "generatedAt": "2026-09-02T10:00:00Z",
                "audioFiles": {"mp3_44100_128": audio_rel},
                "madeFrom": {
                    "text": "Already rendered.", "cast": "Narrator",
                    "voiceId": narr, "model": "eleven_turbo_v2_5",
                    "stability": 0.5, "similarity": 0.75, "speed": 1.0,
                    "pronunciations": [],
                },
            },
        }}
        flags = gen.flags_from_state(root, ch, state)
        check("flags_from_state names param drift for a section with no take",
              sid_live in flags
              and flags[sid_live]["kind"] == "params"
              and flags[sid_live]["detail"] == ["speed"]
              and flags[sid_live]["since"] == "2026-09-01T10:00:00Z",
              str(flags))
        check("flags_from_state skips sections that already have a take",
              sid_done not in flags, str(flags))
        # Newer matching madeFrom wins when two old entries share the text.
        state["sections"]["d" * 32] = {
            "generatedAt": "2026-09-03T10:00:00Z",
            "madeFrom": {
                "text": "Same words here.", "cast": "Narrator",
                "voiceId": narr, "model": "eleven_turbo_v2_5",
                "stability": 0.5, "similarity": 0.75, "speed": 1.0,
                "pronunciations": [{"term": "Dharmic", "say": "DAR-mik"}],
            },
        }
        flags = gen.flags_from_state(root, ch, state)
        check("flags_from_state pairs to the newest matching madeFrom",
              flags[sid_live]["since"] == "2026-09-03T10:00:00Z"
              and flags[sid_live]["detail"] == [
                  "speed", "removed Dharmic"], str(flags))
    finally:
        shutil.rmtree(root, ignore_errors=True)
def check_generation_helpers() -> None:
    """Pure helpers that name moved takes, stitch files, and status cards.

    Exercised only indirectly through `check_generation`'s fixture board —
    these pins cover the edge cases that board never hits (empty diffs,
    missing ids, filename hygiene, truncation)."""
    from authorlm import generation as gen

    check("sanitise_filename keeps safe characters and collapses the rest",
          gen.sanitise_filename("Kindness Ch.1!") == "Kindness_Ch.1"
          and gen.sanitise_filename("a/b:c") == "a_b_c"
          and gen.sanitise_filename("___") == "untitled"
          and gen.sanitise_filename("") == "untitled"
          and gen.sanitise_filename("ok-name_1.mp3") == "ok-name_1.mp3")

    chapter = {"sections": [
        {"id": "h1", "type": "heading", "text": "Title"},
        {"id": "a" * 32, "type": "speech", "text": "First."},
        {"id": "silence", "type": "silence"},
        {"id": "b" * 32, "type": "speech", "text": "Second."},
        {"id": "c" * 32, "type": "speech", "text": "Third."},
    ]}
    check("ordinal_of counts speech sections only, 1-based",
          gen.ordinal_of(chapter, "a" * 32) == 1
          and gen.ordinal_of(chapter, "b" * 32) == 2
          and gen.ordinal_of(chapter, "c" * 32) == 3
          and gen.ordinal_of(chapter, "h1") is None
          and gen.ordinal_of(chapter, "missing") is None)

    check("first_words truncates with an ellipsis and keeps short text whole",
          gen.first_words("one two three four five six seven eight nine", 8)
          == "one two three four five six seven eight…"
          and gen.first_words("short", 8) == "short"
          and gen.first_words("", 8) == "")

    old_p = [{"term": "Dharmic", "say": "DAR-mik"},
             {"term": "Epictetus", "say": "ep-ih-TEE-tus"}]
    new_p = [{"term": "Dharmic", "say": "DHAR-mik"},
             {"term": "Basilides", "say": "ba-SIL-ih-deez"}]
    check("pronunciation_diff names adds, changes, and removals",
          gen.pronunciation_diff(old_p, new_p)
          == ["Dharmic: DAR-mik → DHAR-mik",
              "added Basilides → ba-SIL-ih-deez",
              "removed Epictetus"]
          and gen.pronunciation_diff([], []) == []
          and gen.pronunciation_diff(old_p, old_p) == [])

    base = {"voiceId": "v1", "cast": "Narrator", "model": "eleven_turbo_v2_5",
            "stability": 0.5, "similarity": 0.75, "speed": 1.0,
            "pronunciations": []}
    check("param_diff names voice, model, and numeric drifts",
          gen.param_diff(base, {**base, "voiceId": "v2", "cast": "Other"})
          == ["voice"]
          and gen.param_diff(base, {**base, "model": "eleven_multilingual_v2"})
          == ["model"]
          and gen.param_diff(base, {**base, "stability": 0.6,
                                    "similarity": 0.8, "speed": 1.1})
          == ["stability", "similarity", "speed"]
          and gen.param_diff(
              {**base, "pronunciations": old_p},
              {**base, "pronunciations": new_p})
          == ["Dharmic: DAR-mik → DHAR-mik",
              "added Basilides → ba-SIL-ih-deez",
              "removed Epictetus"])
    check("param_diff falls back to 'parameters' when nothing named differs",
          gen.param_diff(base, dict(base)) == ["parameters"]
          and gen.param_diff({}, {"pronunciations": []}) == ["parameters"])


def check_generation() -> None:
    """generate / retake / stitch / status on a copy of the fixture, with
    a fake ElevenLabs (docs/audiobook-review-design.md §4–§5)."""
    from authorlm import generation as gen

    book = _book_copy()
    ws, _out = _workspace(book)
    manuscript, db = _manuscript(ws)
    root = book / "_audio"
    try:
        # The state schema, read and written the way types.rs does.
        state = gen.load_state(root, "sermons")
        check("state loads with the Rust schema's keys",
              state["schema"] == 1 and "sections" in state
              and "stitched" in state and "stitchKeys" in state)
        check("stitch key matches the Rust literal for the fixture chapter",
              gen.stitch_key(gen.load_chapter(root, gen.load_book(root), "sermons"))
              == "de5c3f1b0200c99c")
        check("fold pairs curly and straight quotes",
              gen.fold("“O Stranger” — said he") == gen.fold('"o stranger" - said he'))

        # The cold reason line: kindness's last paragraph pairs to the
        # fixture's old take by text and names what moved since it.
        report = gen.status(manuscript, "kindness")
        ch = report["chapters"][0]
        check("status counts the chapter", ch["total"] == 4 and ch["generated"] == 0
              and ch["remaining"] == 4, str(ch)[:300])
        moved = {m["ordinal"]: m for m in ch["moved"]}
        check("a paragraph without a take pairs to its last take by text and "
              "names each change since", 4 in moved
              and moved[4]["detail"] == ["speed", "removed Dharmic"]
              and moved[4]["since"] == "2026-09-01T10:00:00Z", str(ch["moved"]))
        lines = gen.describe_status(report)
        check("the board prints one line per fact",
              lines[0].startswith("kindness  4 paragraphs · 0 previewed · 0 generated")
              and any("¶ 4 speed, removed Dharmic" in ln for ln in lines), "\n".join(lines))
        found = gen.status(manuscript, find="ear only")["find"]
        check("--find resolves words to a paragraph with its ordinal",
              len(found) == 1 and found[0]["stem"] == "kindness"
              and found[0]["ordinal"] == 3, str(found))
        check("a find prints only its matches",
              gen.describe_status(gen.status(manuscript, find="ear only"))
              == ["kindness ¶ 3 ○ 6f869a3f… «This paragraph is for the ear only.»"])

        # Addressing.
        chapter = gen.load_chapter(root, gen.load_book(root), "kindness")
        ids = [s["id"] for s in gen.speech_of(chapter)]
        check("paragraph numbers and ranges resolve in chapter order",
              gen.resolve_paragraphs(chapter, "4,2-3") == ids[1:4])
        check("an id prefix resolves too",
              gen.resolve_paragraphs(chapter, ids[0][:8]) == ids[:1])
        for bad, why in (("9", "the chapter has 4"), ("x", "neither"),
                         ("0f0f0f0f", "no paragraphs match")):
            try:
                gen.resolve_paragraphs(chapter, bad)
                check(f"'{bad}' is refused", False)
            except audio.AudioError as err:
                check(f"'{bad}' is refused by name", why in str(err), str(err))

        # Generate with a fake ElevenLabs. Each render re-reads the state.
        log: list = []
        client = audio.ElevenLabs("k", opener=_opener(log, {
            "/text-to-speech/": (b"MP3BYTES", {"request-id": "req-new"}),
            "/user/subscription": ({"character_count": 100, "character_limit": 1000}, {}),
        }))
        dry = gen.generate(manuscript, "kindness", remaining=True, dry_run=True,
                           client=client)
        check("a dry run plans every paragraph without a take and spends nothing",
              len(dry["planned"]) == 4 and dry["characters"] == sum(
                  len(s["text"]) for s in gen.speech_of(chapter))
              and not log and dry["rendered"] == [])
        seen: list[str] = []
        result = gen.generate(manuscript, "kindness", spec="2-3", client=client,
                              progress=seen.append)
        check("generate renders the named paragraphs at the book's quality",
              [r["ordinal"] for r in result["rendered"]] == [2, 3]
              and result["quality"] == "mp3_44100_128"
              and all((root / r["rel"]).read_bytes() == b"MP3BYTES"
                      for r in result["rendered"]), str(result)[:400])
        check("progress names the paragraph", seen == ["kindness ¶ 2 (1/2)",
                                                       "kindness ¶ 3 (2/2)"], str(seen))
        state = gen.load_state(root, "kindness")
        entry = state["sections"][ids[1]]
        check("the take is recorded in the Rust schema, with what it was made from",
              re.fullmatch(rf"audio/{ids[1]}\.\d{{8}}T\d{{6}}Z\.mp3_44100_128\.mp3",
                           entry["audioFiles"]["mp3_44100_128"])
              and entry["audioFiles"]["mp3_44100_128"].split(".")[1]
              == re.sub("[-:]", "", entry["generatedAt"])
              and entry["requestId"] == "req-new"
              and entry["generatedAt"].endswith("Z")
              and entry["madeFrom"]["text"].startswith("The Dharmic")
              and entry["madeFrom"]["speed"] == 1.0
              and entry["madeFrom"]["pronunciations"] == [], json.dumps(entry)[:400])
        check("the fixture's old entry survives the save (unknown entries are kept)",
              "0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f" in state["sections"])
        tts_calls = [c for c in log if "/text-to-speech/" in c[1]]
        second = tts_calls[1][2]
        check("continuity: the previous text rides along, never next_text; ids only when recent",
              second["previous_text"].startswith("The Dharmic")
              and "next_text" not in second
              and second["previous_request_ids"] == ["req-new"]
              and "next_request_ids" not in second, json.dumps(second)[:500])
        check("the account is read after spending",
              result["account"] == {"used": 100, "limit": 1000, "remaining": 900})

        # Guard 2: a done id is never re-rendered by generate.
        before = len(log)
        again = gen.generate(manuscript, "kindness", spec="2", client=client)
        check("generate skips a done paragraph and says so",
              again["rendered"] == [] and [p["ordinal"] for p in again["skipped"]] == [2]
              and len([c for c in log[before:] if "/text-to-speech/" in c[1]]) == 0)
        rest = gen.generate(manuscript, "kindness", remaining=True, client=client)
        check("--remaining renders only what lacks a take",
              [r["ordinal"] for r in rest["rendered"]] == [1, 4])
        check("the moved flag clears once the paragraph has its take",
              gen.status(manuscript, "kindness")["chapters"][0]["moved"] == [])

        # Retake re-renders a done id, and only on that word.
        stamp_before = gen.load_state(root, "kindness")["sections"][ids[1]]["generatedAt"]
        old = root / entry["audioFiles"]["mp3_44100_128"]
        old.write_bytes(b"OLD")
        took = gen.generate(manuscript, "kindness", spec="2", retake=True, client=client)
        now_in_use = gen.take_of(root, gen.load_state(root, "kindness"), ids[1], "mp3_44100_128")
        check("a retake is the take in use, and the earlier recording stays on disk",
              [r["ordinal"] for r in took["rendered"]] == [2]
              and (root / now_in_use).read_bytes() == b"MP3BYTES"
              and old.read_bytes() == b"OLD" and root / now_in_use != old
              and gen.load_state(root, "kindness")["sections"][ids[1]]["generatedAt"]
              >= stamp_before)

        # Stitch, with real tiny mp3s standing in for the takes.
        if not gen.find_tool("ffmpeg"):
            print("  SKIP: stitch checks, ffmpeg not found")
        if gen.find_tool("ffmpeg"):
            for sid in ids:
                _mp3(root / gen.take_of(root, gen.load_state(root, "kindness"),
                                        sid, "mp3_44100_128"))
            said: list[str] = []
            st = gen.stitch(manuscript, "kindness", progress=said.append)
            state = gen.load_state(root, "kindness")
            check("stitch writes one file and records it with its key",
                  st["rel"] == "audio/kindness.mp3_44100_128.mp3"
                  and (root / st["rel"]).stat().st_size > 0
                  and state["stitched"]["mp3_44100_128"] == st["rel"]
                  and state["stitchKeys"]["mp3_44100_128"] == gen.stitch_key(chapter)
                  and state["loudnessLufs"] == -20.0 and st["segments"] == len(chapter["sections"])
                  and len(said) == 2, str(st))
            check("silence clips are shared under silence/",
                  any(p.name.startswith("silence_") for p in (root / "silence").iterdir()))
            check("status shows the stitch as fresh",
                  gen.status(manuscript, "kindness")["chapters"][0]["stitchStale"] is False)
            # Corrupt the recorded key while leaving the stitch file in
            # place — the board must flag stale so the author does not
            # ship audio that no longer matches the chapter recipe.
            stale_state = gen.load_state(root, "kindness")
            stale_state["stitchKeys"]["mp3_44100_128"] = "deadbeefdeadbeef"
            gen.save_state(root, "kindness", stale_state)
            check("status flags a stitch whose key no longer matches "
                  "the chapter",
                  gen.status(manuscript, "kindness")["chapters"][0]
                  ["stitchStale"] is True)
            # Restore a matching key so the retake-drop check below is
            # still exercising a fresh stitch path.
            stale_state["stitchKeys"]["mp3_44100_128"] = gen.stitch_key(chapter)
            gen.save_state(root, "kindness", stale_state)
            gen.generate(manuscript, "kindness", spec="1", retake=True, client=client)
            check("a retake drops the stitch, so the chapter reads as not stitched",
                  gen.status(manuscript, "kindness")["chapters"][0]["stitched"] is None)
        else:
            print("  (ffmpeg not on PATH — stitch not exercised)")

        # Previews (review design §6): text with respellings substituted,
        # keyed by id, missing ones rendered, gone ones swept.
        sermons = gen.load_chapter(root, gen.load_book(root), "sermons")
        with_rule = next(s for s in gen.speech_of(sermons) if s["pronunciations"])
        check("the preview text carries the respelling inline",
              with_rule["pronunciations"][0]["term"] not in gen.preview_text(with_rule)
              and audio.alias_for(with_rule["pronunciations"][0]["say"])
              in gen.preview_text(with_rule), gen.preview_text(with_rule)[:200])
        calls: list[tuple[str, str, int]] = []

        def stub(r: Path, sp: dict, v: str, rt: int) -> Path:
            calls.append((sp["id"], v, rt))
            out = gen.preview_path(r, sp["id"])
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(b"PREVIEW")
            return out
        (root / "preview").mkdir(exist_ok=True)
        (root / "preview" / ("ab" * 16 + ".mp3")).write_bytes(b"STALE")
        pv = gen.preview(manuscript, "kindness", renderer=stub, workers=2)
        check("preview renders every paragraph of the chapter that lacks one and "
              "sweeps a preview whose id is gone",
              len(pv["rendered"]) == 4 and pv["kept"] == 0 and pv["swept"] == 1
              and pv["voice"] == "Daniel" and pv["rate"] == 175
              and all((root / "preview" / f"{sid}.mp3").exists() for sid in ids)
              and not (root / "preview" / ("ab" * 16 + ".mp3")).exists(), str(pv)[:300])
        check("the rate follows the cast row's speed", all(c[2] == 175 for c in calls))
        again = gen.preview(manuscript, "kindness", renderer=stub)
        check("a second run keeps what exists", again["rendered"] == [] and again["kept"] == 4)
        forced = gen.preview(manuscript, "kindness", spec="2", renderer=stub, rebuild=True)
        check("--rebuild re-renders the named paragraph only",
              [r["id"] for r in forced["rendered"]] == [ids[1]])
        whole = gen.preview(manuscript, None, renderer=stub)
        check("the whole book previews every chapter, credits included",
              set(whole["chapters"]) >= {"_opening-credits", "sermons", "about"}
              and len(whole["rendered"]) > 4)
        st = gen.status(manuscript, "kindness")["chapters"][0]
        check("status counts previews and names them per paragraph",
              st["previewed"] == 4 and st["sections"][0]["preview"] == f"preview/{ids[0]}.mp3")
        # stitch --preview: the free stand-in narration of one chapter.
        if not gen.find_tool("ffmpeg"):
            print("  SKIP: stitch --preview checks, ffmpeg not found")
        if gen.find_tool("ffmpeg"):
            said_ids: list[str] = []

            def mp3_stub(r: Path, sp: dict, v: str, rt: int) -> Path:
                said_ids.append(sp["id"])
                out = gen.preview_path(r, sp["id"])
                out.parent.mkdir(parents=True, exist_ok=True)
                _mp3(out, 0.5)
                return out
            gen.preview_path(root, ids[0]).unlink()
            for sid in ids[1:]:
                _mp3(gen.preview_path(root, sid), 0.5)
            ps = gen.stitch_preview(manuscript, "kindness", renderer=mp3_stub)
            out = root / "preview" / "chapters" / "kindness.mp3"
            sidecar = json.loads((root / "preview" / "chapters" /
                                  "kindness.sections.json").read_text())
            silences = sum(s["durationMs"] for s in chapter["sections"]
                           if s.get("type") != "speech") / 1000.0
            check("stitch --preview renders only the missing preview, then stitches "
                  "every section in order",
                  said_ids == [ids[0]] and ps["rendered"] == 1
                  and Path(ps["path"]).resolve() == out.resolve() and out.stat().st_size > 0
                  and ps["sections"] == len(ids), str(ps))
            check("the stitched preview lasts the clips plus the silences",
                  abs(ps["duration_s"] - (0.5 * len(ids) + silences)) < 0.15, str(ps))
            spans = sidecar["sections"]
            check("the sidecar names each speech section with its line, text and span",
                  [s["id"] for s in spans] == ids
                  and all(set(s) >= {"id", "line", "text", "start_s", "end_s"} for s in spans)
                  and spans[0]["line"] == gen.speech_of(chapter)[0]["source"]["line"]
                  and all(abs((s["end_s"] - s["start_s"]) - 0.5) < 0.05 for s in spans)
                  and all(a["end_s"] <= b["start_s"] for a, b in zip(spans, spans[1:])),
                  str(spans)[:400])
            again_ps = gen.stitch_preview(manuscript, "kindness", renderer=mp3_stub)
            check("a second stitch --preview renders nothing", again_ps["rendered"] == 0
                  and said_ids == [ids[0]])
        if sys.platform != "darwin" or not gen.find_tool("ffmpeg"):
            print("  SKIP: real `say` render checks, they need macOS and ffmpeg")
        if sys.platform == "darwin" and gen.find_tool("ffmpeg"):
            real = gen.render_preview(root, {"id": "c" * 32, "text": "A short test.",
                                             "speed": 1.0, "pronunciations": []},
                                      "Daniel", 175)
            check("a real say render produces an mp3", real.stat().st_size > 1000)
            from authorlm import take_edges as _te
            _s = _te.decode(gen.find_tool("ffmpeg"), real)
            _db = _te.frame_db(_s[:_te.SR])
            _first = next((i for i, d in enumerate(_db) if d > _te.QUIET_DB), None)
            check("a say preview opens with silence, so a starting player keeps the first word",
                  _first is not None and _first * 10 >= gen.PREVIEW_LEAD_MS - 20, _first)
            real.unlink()
            # A voice that renders silence for a dash (Jamie (Premium) on
            # "Thursday, February 2nd - day"): the stub says nothing when
            # the text has a dash, so only the comma retry makes sound.
            stub = root / "say-stub.sh"
            stub.write_text('#!/bin/sh\nf="$6"\nif grep -q -- "-" "$f"; then '
                            ': > "$f"; fi\nexec say -v Daniel -f "$f" -o "$8"\n')
            stub.chmod(0o755)
            dashed = gen.render_preview(root, {"id": "d" * 32, "pronunciations": [],
                                               "text": "One day - Thursday, again.",
                                               "speed": 1.0}, "Daniel", 175, say=str(stub))
            check("a silent render is retried with the dashes read as commas",
                  dashed.stat().st_size > 1000)
            dashed.unlink()
        out, code = run_cli("-w", str(ws), "audio", "preview", "-m", "Scratch")
        check("audio preview needs a chapter or --all", code != 0 and "--all" in out, out)

        # #173 moves fixture voice declarations without changing golden JSON.
        # Export the copied sources before asserting freshness; checkout mtimes
        # are not evidence that the golden manifest was exported after them.
        audio.export(db, manuscript, resolve_dictionary=False)
        # The stale banner: a source saved after the export.
        fresh = gen.export_staleness(manuscript)
        check("a fresh export is not stale", fresh["stale"] is False and fresh["changed"] == [],
              str(fresh))
        import os as _os, time as _time
        future = _time.time() + 5
        _os.utime(book / "kindness.md", (future, future))
        _os.utime(root / "cast.md", (future, future))
        st_ = gen.export_staleness(manuscript)
        check("a source saved after the export names itself",
              st_["stale"] is True and st_["changed"] == ["_audio/cast.md", "kindness.md"], str(st_))
        board = gen.describe_status(gen.status(manuscript, "kindness"))
        check("the board says STALE and names the files",
              any(ln.startswith("STALE") and "kindness.md" in ln for ln in board), "\n".join(board))
        _os.utime(book / "kindness.md", None)
        _os.utime(root / "cast.md", None)
        report_ = audio.export(db, manuscript, resolve_dictionary=False)
        check("an export that rewrites nothing still clears it",
              report_["written"] == [] and gen.export_staleness(manuscript)["stale"] is False,
              str(gen.export_staleness(manuscript)))

        # The CLI road.
        out, code = run_cli("-w", str(ws), "audio", "status", "kindness", "-m", "Scratch")
        check("audio status prints the board",
              code == 0 and "kindness  4 paragraphs · 4 previewed" in out, out)
        out, code = run_cli("-w", str(ws), "audio", "generate", "kindness", "-p", "2",
                            "--dry-run", "-m", "Scratch")
        check("audio generate refuses a done paragraph without spending",
              code == 0 and "already has a take" in out and "retake kindness -p 2" in out, out)
        out, code = run_cli("-w", str(ws), "audio", "retake", "kindness", "-m", "Scratch")
        check("audio retake needs -p", code != 0 and "-p" in out, out)
        out, code = run_cli("-w", str(ws), "audio", "generate", "nope", "--remaining",
                            "-m", "Scratch")
        check("an unknown chapter is refused by name", code != 0 and "no chapter 'nope'" in out, out)
    finally:
        shutil.rmtree(ws, ignore_errors=True)
        shutil.rmtree(book, ignore_errors=True)


def check_audiobook_page() -> None:
    """The review page's backend (docs/audiobook-review-design.md §3):
    status, jobs on one queue, the audio routes with ranges."""
    from authorlm import audiobook, audiobook_server, generation as gen

    book = _book_copy()
    ws, _out = _workspace(book)
    root = book / "_audio"
    log: list = []
    audiobook.CLIENT_FACTORY = lambda: audio.ElevenLabs("k", opener=_opener(log, {
        "/text-to-speech/": (b"MP3BYTES", {"request-id": "req-page"}),
        "/user/subscription": ({"character_count": 5, "character_limit": 105}, {}),
    }))

    def stub(r: Path, sp: dict, v: str, rt: int) -> Path:
        out = gen.preview_path(r, sp["id"])
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"PREVIEW-" + sp["id"].encode())
        return out
    audiobook.PREVIEW_RENDERER = stub
    audiobook._SESSIONS.clear()
    try:
        s = audiobook.session(str(ws), "Scratch", inline=True)
        # #173's migrated source fixture must be exported before the page
        # promises a fresh manifest; golden checkout mtimes are arbitrary.
        audio.export(s.db, s.manuscript, resolve_dictionary=False)
        st = s.status()
        check("status lists every chapter with counts and opens none",
              [c["stem"] for c in st["book"]["chapters"]][:2] == ["_opening-credits", "sermons"]
              and st["chapter"] is None and st["doc"]["state"] == ""
              and st["export"]["stale"] is False, str(st)[:300])
        st = s.status("kindness")
        ch = st["chapter"]
        check("a chapter comes with its paragraphs, text, and audio urls",
              ch["total"] == 4 and ch["sections"][1]["text"].startswith("The Dharmic")
              and ch["sections"][1]["preview"] is None and ch["sections"][1]["takeUrl"] is None
              and ch["sections"][1]["previewUrl"]
              == f"/preview/kindness/{ch['sections'][1]['id']}.mp3?m=Scratch&v={quote(st['previewVoice']['current'])}"
              and ch["sections"][3]["moved"]["detail"] == ["speed", "removed Dharmic"], str(ch)[:400])
        job = s.enqueue("preview", stem="kindness")
        check("a preview job runs inline in tests and reports",
              job["state"] == "done" and "4 preview(s) rendered" in job["message"], str(job))
        st = s.status("kindness")
        job = s.enqueue("preview", stem="kindness", rebuild=True)
        check("a rebuild preview job re-renders the previews already there",
              job["state"] == "done" and "4 preview(s) rendered" in job["message"], str(job))
        check("preview urls name their chapter and manuscript",
              st["chapter"]["sections"][0]["previewUrl"]
              == f"/preview/kindness/{st['chapter']['sections'][0]['id']}.mp3?m=Scratch&v={quote(st['previewVoice']['current'])}")
        # The lazy listen: a missing preview renders when it is asked for.
        lazy = ch["sections"][2]["id"]
        gen.preview_path(s.root, lazy).unlink()
        got = audiobook.audio_file_for(s, f"/preview/kindness/{lazy}.mp3")
        check("a missing preview renders on request",
              got is not None and got.read_bytes() == b"PREVIEW-" + lazy.encode())
        check("an id the chapter does not have renders nothing",
              audiobook.audio_file_for(s, f"/preview/kindness/{'0' * 32}.mp3") is None)
        job = s.enqueue("generate", stem="kindness", ids=[ch["sections"][1]["id"]])
        check("a generate job carries its cost and ordinal and renders",
              job["characters"] == ch["sections"][1]["characters"] and job["ordinals"] == [2]
              and job["state"] == "done" and "1 paragraph(s) rendered" in job["message"], str(job))
        check("the account is read after a paid job", s.account and s.account["remaining"] == 100)
        try:
            s.enqueue("generate", stem="kindness", ids=[ch["sections"][1]["id"]])
            check("a second tap on a done paragraph is refused at enqueue", False)
        except ValueError as err:
            check("a second tap on a done paragraph is refused at enqueue",
                  "already has a take" in str(err), str(err))
        job = s.enqueue("retake", stem="kindness", ids=[ch["sections"][1]["id"]])
        check("retake re-renders", job["state"] == "done" and "re-rendered" in job["message"])
        job = s.enqueue("generate", stem="kindness", remaining=True)
        check("generate remaining renders the rest", job["ordinals"] == [1, 3, 4]
              and job["state"] == "done", str(job))
        try:
            s.enqueue("stitch", stem="nope")
            check("an unknown chapter is refused", False)
        except audio.AudioError as err:
            check("an unknown chapter is refused by name", "no chapter 'nope'" in str(err))
        check("a fresh export wants no refresh", s.wants_refresh() is False)
        import os as _os2, time as _t2
        # Age the export instead of post-dating the source: the refresh
        # touches the book file with the real clock, and a source from the
        # future would keep the want alive.
        for p_ in [root / "audiobook.json", *(root / "chapters").glob("*.json")]:
            _os2.utime(p_, (_t2.time() - 60, _t2.time() - 60))
        _os2.utime(book / "kindness.md", None)
        check("a source newer than the export wants a refresh", s.wants_refresh() is True)
        job = s.enqueue("refresh", stem="kindness")
        check("the refresh re-exports and clears the want", s.wants_refresh() is False)
        check("the refresh renders no previews", "rendered" not in job["message"], job["message"])
        jobs = s.jobs()
        check("jobs lists the recent ones newest last",
              jobs["running"] is None and jobs["queued"] == []
              and [j["kind"] for j in jobs["recent"]] == ["preview", "preview", "generate", "retake", "generate", "refresh"])
        stamp = s.root / gen.PREVIEW_DIR / gen.PREVIEW_STAMP
        stamp.write_text("Another Voice\n175\n", encoding="utf-8")
        _os2.utime(book / "kindness.md", None)
        for p_ in [root / "audiobook.json", *(root / "chapters").glob("*.json")]:
            _os2.utime(p_, (_t2.time() - 60, _t2.time() - 60))
        job = s.enqueue("refresh", stem="kindness")
        check("a new preview voice clears every preview on refresh",
              "cleared for the new voice" in job["message"]
              and not list((s.root / gen.PREVIEW_DIR).glob("*.mp3")), job["message"])
        out = audiobook.dispatch("status", {"manuscript": "Scratch", "stem": "kindness"},
                                 workspace=str(ws), inline=True)
        check("dispatch routes to the same session", out["chapter"]["generated"] == 4)
        out = audiobook.dispatch("manuscripts", {"manuscript": "Scratch"},
                                 workspace=str(ws), inline=True)
        check("the dropdown lists the manuscripts with an audio export",
              out == {"current": "Scratch", "manuscripts": ["Scratch"], "comics": []}, str(out))
        # Editing a card on the page: the raw block comes back, the save
        # rewrites only that block, and the paragraph returns under a new
        # id with nothing rendered (2026-10-26).
        ear = ch["sections"][2]
        src = audiobook.dispatch("source", {"manuscript": "Scratch", "stem": "kindness",
                                            "id": ear["id"]}, workspace=str(ws), inline=True)
        check("source returns the raw markdown block and its place",
              src == {"file": "kindness.md", "line": 9,
                      "markdown": "[Only: audio]\nThis paragraph is for the ear only.\n[/Only]"}, str(src))
        head = audiobook.dispatch("source", {"manuscript": "Scratch", "stem": "kindness",
                                             "id": ch["sections"][0]["id"]},
                                  workspace=str(ws), inline=True)
        check("a heading's source keeps its markdown",
              head["markdown"] == "# **Kindness that Kills**" and head["line"] == 1, str(head))
        before = (book / "kindness.md").read_text(encoding="utf-8")
        same = audiobook.dispatch("edit", {"manuscript": "Scratch", "stem": "kindness",
                                           "id": ear["id"], "markdown": src["markdown"] + "\n"},
                                  workspace=str(ws), inline=True)
        check("saving unchanged text writes nothing and runs no job",
              same["changed"] is False and same["job"] is None
              and (book / "kindness.md").read_text(encoding="utf-8") == before, str(same))
        out = audiobook.dispatch("edit", {"manuscript": "Scratch", "stem": "kindness",
                                          "id": ear["id"],
                                          "markdown": "[Only: audio]\nThis paragraph is for the *ear* alone.\n[/Only]"},
                                 workspace=str(ws), inline=True)
        after = (book / "kindness.md").read_text(encoding="utf-8")
        check("edit rewrites only that block and refreshes",
              out["changed"] is True and out["job"]["kind"] == "refresh"
              and out["job"]["state"] == "done"
              and after == before.replace("This paragraph is for the ear only.",
                                          "This paragraph is for the *ear* alone."), str(out))
        st = s.status("kindness")
        new_ear = st["chapter"]["sections"][2]
        check("the edited paragraph returns under a new id with nothing rendered",
              new_ear["id"] != ear["id"] and new_ear["text"] == "This paragraph is for the ear alone."
              and new_ear["take"] is None and new_ear["preview"] is None
              and st["chapter"]["generated"] == 3, str(new_ear))
        try:
            audiobook.dispatch("edit", {"manuscript": "Scratch", "stem": "kindness",
                                        "id": ear["id"], "markdown": "late"},
                               workspace=str(ws), inline=True)
            check("a save against the old id is refused", False)
        except LookupError as err:
            check("a save against the old id is refused by name", "no paragraph" in str(err), str(err))
        try:
            audiobook.dispatch("edit", {"manuscript": "Scratch", "stem": "kindness",
                                        "id": new_ear["id"], "markdown": "  \n"},
                               workspace=str(ws), inline=True)
            check("an empty save is refused", False)
        except audio.AudioError as err:
            check("an empty save is refused by name", "empty" in str(err), str(err))
        # The Push button (2026-10-26): the chapter's file goes to its
        # tab through gdocs.push_doc, and the Doc line shows the stamp.
        from authorlm import gdocs
        st = s.status("kindness")
        check("the Doc line reads 'never pushed' before any push", st["doc"]["at"] is None, str(st["doc"]))
        pushed: list = []
        real = (gdocs.push_doc, gdocs.get_service, gdocs.get_docs_service)
        gdocs.get_service = lambda *a, **k: "drive"
        gdocs.get_docs_service = lambda *a, **k: "docs"
        def fake_push(db, manuscript, query, **kw):
            pushed.append((query, kw["service"], kw["docs_service"]))
            meta = gdocs._mapping(db, manuscript)
            meta.setdefault("gdocs", {})[query] = {"tab_id": "t1", "pushed_at": "2026-10-26T12:00:00Z"}
            gdocs._save_mapping(db, manuscript, meta)
            return {"relpath": query, "url": "https://docs.google.com/document/d/x/edit?tab=t1", "held": [{"a": 1}]}
        def fake_push(db, manuscript, query, **kw):
            pushed.append((query, kw["service"], kw["docs_service"]))
            assert kw.get("guard") is True, "the page pushes guarded"
            meta = gdocs._mapping(db, manuscript)
            meta.setdefault("gdocs", {})[query] = {"tab_id": "t1", "pushed_at": "2026-10-26T12:00:00Z"}
            gdocs._save_mapping(db, manuscript, meta)
            return {"relpath": query, "url": "https://docs.google.com/document/d/x/edit?tab=t1", "held": [{"a": 1}]}
        gdocs.push_doc = fake_push
        try:
            job = s.enqueue("push", stem="kindness")
        finally:
            gdocs.push_doc, gdocs.get_service, gdocs.get_docs_service = real
        check("a push job sends the chapter's file to its tab with the services",
              pushed == [("kindness.md", "drive", "docs")] and job["state"] == "done"
              and job["message"] == "pushed kindness.md to the Doc · 1 paragraph(s) held under open comments", str(job))
        st = s.status("kindness")
        check("the Doc line shows the push's stamp and state",
              st["doc"]["at"] == "2026-10-26T12:00:00Z" and st["doc"]["state"] == "pushed from the page"
              and st["doc"]["detail"].endswith("tab=t1"), str(st["doc"]))
        check("another chapter has its own stamp", s.status("sermons")["doc"]["at"] is None)
        # The guard itself, at push_doc: it reads the three-way state and
        # refuses doc_ahead and conflict; local_ahead and unchanged pass.
        meta = gdocs._mapping(s.db, s.manuscript)
        meta.setdefault("gdocs", {})["_master_id"] = "m1"
        meta["gdocs"]["kindness.md"] = {"tab_id": "t1", "pushed_hash": "abc"}
        gdocs._save_mapping(s.db, s.manuscript, meta)
        # Two writers overlap (2026-10-26): a push of one tab loads the
        # metadata, another tab's push lands, then the first saves. The
        # second tab's pushed_hash must survive the first's save.
        slow = gdocs._mapping(s.db, s.manuscript)
        quick = gdocs._mapping(s.db, s.manuscript)
        quick["gdocs"]["other.md"] = {"tab_id": "t2", "pushed_hash": "new"}
        gdocs._save_mapping(s.db, s.manuscript, quick)
        slow["gdocs"]["kindness.md"]["pushed_at"] = "now"
        gdocs._save_mapping(s.db, s.manuscript, slow)
        after = gdocs._mapping(s.db, s.manuscript)["gdocs"]
        check("a slow save keeps what another writer saved meanwhile",
              after.get("other.md", {}).get("pushed_hash") == "new"
              and after["kindness.md"].get("pushed_at") == "now"
              and after["kindness.md"].get("pushed_hash") == "abc", str(after))
        real_three = gdocs.doc_three_way
        verdicts = {}
        try:
            for state in ("doc_ahead", "conflict", "local_ahead", "unchanged"):
                gdocs.doc_three_way = lambda *a, _st=state, **k: {
                    "state": _st, "base": "a\n\nb\n", "local": "a\n\nb local\n",
                    "doc": "a doc\n\nb\n"}
                try:
                    gdocs._refuse_doc_changed(s.db, s.manuscript,
                                              gdocs.manuscript_bridge(s.manuscript),
                                              "kindness.md", None, None)
                    verdicts[state] = "passes"
                except gdocs.DocChanged:
                    verdicts[state] = "refused"
        finally:
            gdocs.doc_three_way = real_three
        gdocs.doc_three_way = lambda *a, **k: {
            "state": "conflict", "base": "a\n\nb\n\nc\n",
            "doc": "a doc\n\nb\n\nc\n", "local": "a doc\n\nb\n\nc local\n"}
        try:
            gdocs._refuse_doc_changed(s.db, s.manuscript,
                                      gdocs.manuscript_bridge(s.manuscript),
                                      "kindness.md", None, None)
            verdicts["merged"] = "passes"
        except gdocs.DocChanged:
            verdicts["merged"] = "refused"
        finally:
            gdocs.doc_three_way = real_three
        # A conflict settled by hand (2026-10-26, bind-again.md): the
        # file took the Doc's paragraph and changed the line right after
        # it, so git's merge calls the two adjacent hunks a conflict;
        # nothing of the Doc's is lost, and the push goes through.
        base3 = "x\n\na\n\nb\n\nc\n\nd\n"
        doc3 = "x\n\nA\n\nn1\n\nb\n\nn2\n\nc\n\nd\n"
        for name, local in (("settled", "x\n\nA\n\nn1\n\nB\n\nn2\n\nc\n\nd\n"),
                            ("lost", "x\n\nA\n\nB\n\nn2\n\nc\n\nd\n")):
            gdocs.doc_three_way = lambda *a, _l=local, **k: {
                "state": "conflict", "base": base3, "doc": doc3, "local": _l}
            try:
                gdocs._refuse_doc_changed(s.db, s.manuscript,
                                          gdocs.manuscript_bridge(s.manuscript),
                                          "kindness.md", None, None)
                verdicts[name] = "passes"
            except gdocs.DocChanged:
                verdicts[name] = "refused"
            finally:
                gdocs.doc_three_way = real_three
        check("a settled conflict next to a local edit pushes; a dropped Doc edit does not",
              (verdicts.pop("settled"), verdicts.pop("lost")) == ("passes", "refused"))
        merged_ok = verdicts.pop("merged")
        check("a file the Doc's edits were merged into is let through",
              merged_ok == "passes", merged_ok)
        check("the guard refuses a moved tab and passes a local-only change",
              verdicts == {"doc_ahead": "refused", "conflict": "refused",
                           "local_ahead": "passes", "unchanged": "passes"}, str(verdicts))
        # The guard: a tab edited since the last push is never overwritten.
        def changed_push(db, manuscript, query, **kw):
            raise gdocs.DocChanged(f"{query}: {gdocs.DOC_CHANGED}")
        gdocs.get_service = lambda *a, **k: "drive"
        gdocs.get_docs_service = lambda *a, **k: "docs"
        gdocs.push_doc = changed_push
        try:
            job = s.enqueue("push", stem="kindness")
        finally:
            gdocs.push_doc, gdocs.get_service, gdocs.get_docs_service = real
        check("a push over a changed tab fails with the plain status",
              job["state"] == "failed"
              and job["message"] == "kindness.md: did not push; doc has changed. pull first", str(job))
        pulled: list = []
        real_pull = gdocs.pull_doc
        gdocs.get_service = lambda *a, **k: "drive"
        gdocs.get_docs_service = lambda *a, **k: "docs"
        def fake_pull(db, manuscript, query=None, **kw):
            pulled.append(query)
            return {"changed": [], "unchanged": [query], "conflicts": []}
        gdocs.pull_doc = fake_pull
        try:
            job = s.enqueue("pull", stem="kindness")
        finally:
            gdocs.pull_doc, gdocs.get_service, gdocs.get_docs_service = real_pull, real[1], real[2]
        check("a pull job brings down only the chapter's own tab",
              pulled == ["kindness.md"] and job["state"] == "done"
              and job["message"] == "the Doc matches kindness.md", str(job))
        # The server opened without -m (key "*"); the page then names the
        # manuscript, and must reach the same session, never a second worker.
        audiobook._SESSIONS[(str(ws), "*")] = audiobook._SESSIONS.pop((str(ws), "Scratch"))
        check("a named manuscript finds the session the default opened",
              audiobook.session(str(ws), "Scratch") is s
              and (str(ws), "Scratch") not in audiobook._SESSIONS)
        try:
            audiobook.dispatch("dance", {"manuscript": "Scratch"}, workspace=str(ws))
            check("an unknown method is refused", False)
        except ValueError as err:
            check("an unknown method is refused by name", "dance" in str(err))

        # The audio routes and the range handling, over a real socket.
        import http.server, threading, urllib.request, urllib.error
        server = http.server.ThreadingHTTPServer(
            ("127.0.0.1", 0), audiobook_server.make_handler(str(ws), "Scratch"))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{server.server_port}"
        try:
            with urllib.request.urlopen(f"{base}/") as resp:
                page = resp.read().decode("utf-8")
            check("the server serves the built page at /", resp.status == 200
                  and "/api/audiobook" in page)
            sid = ch["sections"][0]["id"]
            with urllib.request.urlopen(f"{base}/preview/kindness/{sid}.mp3") as resp:
                body = resp.read()
            check("a preview streams whole with Accept-Ranges",
                  resp.status == 200 and body == b"PREVIEW-" + sid.encode()
                  and resp.headers["Accept-Ranges"] == "bytes")
            req = urllib.request.Request(f"{base}/preview/kindness/{sid}.mp3", headers={"Range": "bytes=8-11"})
            with urllib.request.urlopen(req) as resp:
                part = resp.read()
            check("a byte range answers 206 with the slice",
                  resp.status == 206 and part == sid.encode()[:4]
                  and resp.headers["Content-Range"] == f"bytes 8-11/{8 + 32}")
            with urllib.request.urlopen(f"{base}/take/kindness/{ch['sections'][1]['id']}.mp3") as resp:
                check("a take streams from the book's quality", resp.read() == b"MP3BYTES")
            with urllib.request.urlopen(
                    f"{base}/take/kindness/{ch['sections'][1]['id']}.mp3?m=Scratch&at=123") as resp:
                check("the recording's time in the address changes nothing the server sends",
                      resp.read() == b"MP3BYTES")
            with urllib.request.urlopen(f"{base}/preview/kindness/{sid}.mp3?m=Scratch") as resp:
                check("?m= names the manuscript an audio url plays from",
                      resp.read() == b"PREVIEW-" + sid.encode())
            try:
                urllib.request.urlopen(f"{base}/preview/kindness/{sid}.mp3?m=Nowhere")
                check("an unknown ?m= manuscript is a 404", False)
            except urllib.error.HTTPError as err:
                check("an unknown ?m= manuscript is a 404", err.code == 404)
            try:
                urllib.request.urlopen(f"{base}/take/kindness/{'0' * 32}.mp3")
                check("a missing take is a 404", False)
            except urllib.error.HTTPError as err:
                check("a missing take is a 404", err.code == 404)
            try:
                urllib.request.urlopen(f"{base}/preview/../../audiobook.json")
                check("a path outside the audio routes is refused", False)
            except urllib.error.HTTPError as err:
                check("a path outside the audio routes is refused", err.code == 404)
            req = urllib.request.Request(f"{base}/api/audiobook", method="POST",
                                         data=json.dumps({"method": "status", "params": {"stem": "kindness"}}).encode(),
                                         headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req) as resp:
                body = json.loads(resp.read())
            check("POST /api/audiobook answers with the envelope and the server's manuscript",
                  body["ok"] and body["result"]["book"]["manuscript"] == "Scratch"
                  and body["result"]["chapter"]["stem"] == "kindness")
            req = urllib.request.Request(f"{base}/api/workbench", method="POST",
                                         data=json.dumps({"method": "state", "params": {}}).encode(),
                                         headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req) as resp:
                body = json.loads(resp.read())
            check("the same server answers the pronunciation workbench's road",
                  body["ok"] and body["result"]["manuscript"] == "Scratch"
                  and "Basilides" in [t["term"] for t in body["result"]["terms"]], str(body)[:200])

            # CUJ: open Try text and listen to pasted Markdown independently
            # of chapter takes, previews, or manuscript edits.
            try:
                with urllib.request.urlopen(f"{base}/try-text") as resp:
                    check("Try text opens its own view (the Audition page)", "Audition" in resp.read().decode())
            except urllib.error.HTTPError as err:
                check("Try text opens its own view", False, str(err))
            original_files = {p.relative_to(book): p.read_bytes()
                              for p in book.rglob("*") if p.is_file()}
            rendered = []

            def pasted_preview(root, speech, voice, rate):
                rendered.append((speech["text"], voice, rate))
                return stub(root, speech, voice, rate)

            audiobook.PREVIEW_RENDERER = pasted_preview
            headers = {"Content-Type": "application/json", "X-AuthorLM": "1",
                       "Origin": base}

            def try_text(markdown, request_headers=headers):
                return urllib.request.urlopen(urllib.request.Request(
                    f"{base}/api/try-text", method="POST",
                    data=json.dumps({"markdown": markdown}).encode(),
                    headers=request_headers))

            with try_text("# A heading\r\nA **bold** [link](https://example.org)."
                          "\r\n- A list item\r\n\r\n> A quote") as resp:
                check("pasted Markdown returns a playable MP3 response",
                      resp.headers["Content-Type"] == "audio/mpeg"
                      and resp.headers["Cache-Control"] == "no-store"
                      and resp.read().startswith(b"PREVIEW-"))
            voice, rate = gen.preview_settings(s.manuscript)
            check("Try text strips Markdown and uses the Mac preview voice",
                  rendered == [("A heading\n\nA bold link.\n\nA list item\n\nA quote",
                                voice, rate)], str(rendered))
            for paste, request_headers, status in (
                    ("![Only an image](pic.png)", headers, 400),
                    ("a" * 65536, headers, 413),
                    ("some text", {**headers, "Origin": "https://example.org"}, 403)):
                try:
                    with try_text(paste, request_headers):
                        check(f"Try text returns HTTP {status} for invalid input", False)
                except urllib.error.HTTPError as err:
                    check(f"Try text returns HTTP {status} for invalid input",
                          err.code == status, str(err))
            check("Try text leaves the manuscript and its audio files alone",
                  original_files == {p.relative_to(book): p.read_bytes()
                                     for p in book.rglob("*") if p.is_file()})
        finally:
            server.shutdown()
            server.server_close()
        # The preview-voice drop-down: the current voice and Alex are offered;
        # choosing one rewrites only [preview] voice and clears old previews.
        audiobook.INSTALLED_VOICES = lambda: {"Jamie (Premium)", "Alex", "Daniel"}
        pv = s.status("kindness")["previewVoice"]
        check("the preview voice drop-down offers the current voice and Alex",
              pv["choices"][0] == pv["current"] and "Alex" in pv["choices"], str(pv))
        toml_before = (s.root / audio.CONFIG_FILENAME).read_text(encoding="utf-8")
        got_pv = s.set_preview_voice("Alex")
        toml_after = (s.root / audio.CONFIG_FILENAME).read_text(encoding="utf-8")
        check("choosing Alex writes it to [preview] and clears the old previews",
              got_pv["current"] == "Alex" and got_pv["cleared"] >= 1
              and gen.preview_settings(s.manuscript)[0] == "Alex"
              and toml_after.startswith(toml_before.rstrip("\n")[:20]), str(got_pv))
        try:
            s.set_preview_voice("Bad News")
            offered_only = False
        except ValueError:
            offered_only = True
        check("a voice the drop-down does not offer is declined", offered_only)
        s.set_preview_voice("Jamie (Premium)")
        audiobook.INSTALLED_VOICES = lambda: {"Jamie (Premium)", "Daniel"}
        check("a voice missing from the Mac is shown as missing",
              s.preview_voice()["missing"] == ["Alex"], str(s.preview_voice()))
        try:
            s.set_preview_voice("Alex")
            declined = False
        except ValueError as err:
            declined = "not installed" in str(err)
        check("choosing a voice missing from the Mac is declined, naming where to add it", declined)
        audiobook.INSTALLED_VOICES = audiobook.installed_say_voices
    finally:
        audiobook.CLIENT_FACTORY = None
        audiobook.PREVIEW_RENDERER = None
        audiobook._SESSIONS.clear()
        shutil.rmtree(ws, ignore_errors=True)
        shutil.rmtree(book, ignore_errors=True)

def check_audiobook_continuation_edit() -> None:
    """Editing a continuation file's paragraph on the page (2026-10-26, the
    author: "If I edit a continuation type text (like recap for sermon 2)
    in audio view in web ui, will it correctly update the underlying md
    file?"). The card belongs to the chapter it folds into; the edit must
    land in the continuation file and nowhere else, and the Push and Pull
    that follow must act on both files, each failure named by file."""
    from authorlm import audiobook, gdocs, generation as gen

    book = _book_copy()
    (book / "kindness-2.md").write_text(
        "## **Part Two**\n\nThe recap carries on the essay here.\n\n"
        "A second paragraph of the recap.\n", encoding="utf-8")
    toc = (book / "toc.toml").read_text(encoding="utf-8")
    toc = toc.replace('file = "kindness.md"\n',
                      'file = "kindness.md"\n\n[[chapter]]\nfile = "kindness-2.md"\n')
    (book / "toc.toml").write_text(toc, encoding="utf-8")
    (book / "_exports").mkdir(exist_ok=True)
    (book / "_exports" / "settings.toml").write_text(
        'continuation_level = "2"\n', encoding="utf-8")
    ws, _out = _workspace(book)
    audiobook._SESSIONS.clear()
    real = (gdocs.push_doc, gdocs.pull_doc, gdocs.get_service, gdocs.get_docs_service)
    try:
        s = audiobook.session(str(ws), "Scratch", inline=True)
        audio.export(s.db, s.manuscript, resolve_dictionary=False)
        ch = s.status("kindness")["chapter"]
        stems = [c["stem"] for c in s.status()["book"]["chapters"]]
        texts = [sec["text"] for sec in ch["sections"]]
        check("a continuation file folds into its chapter, not a chapter of its own",
              "kindness-2" not in stems
              and "The recap carries on the essay here." in texts, str(stems))
        sec = next(x for x in ch["sections"] if x["text"] == "The recap carries on the essay here.")
        src = s.source("kindness", sec["id"])
        check("source finds the paragraph in the continuation file",
              src["file"] == "kindness-2.md" and src["line"] == 3, str(src))
        before_main = (book / "kindness.md").read_text(encoding="utf-8")
        out = s.edit("kindness", sec["id"], "The recap carries the essay on from here.")
        check("the edit lands in the continuation file only",
              out["changed"] and out["file"] == "kindness-2.md"
              and "The recap carries the essay on from here." in (book / "kindness-2.md").read_text(encoding="utf-8")
              and (book / "kindness.md").read_text(encoding="utf-8") == before_main, str(out))
        ch = s.status("kindness")["chapter"]
        new = next(x for x in ch["sections"] if x["text"] == "The recap carries the essay on from here.")
        check("the edited recap paragraph comes back in its chapter, unrendered",
              new["id"] != sec["id"] and new["take"] is None and new["preview"] is None, str(new))
        head = next(x for x in ch["sections"] if x["text"] == "Part Two")
        s.edit("kindness", head["id"], "## **Part Two, Again**")
        check("a continuation's heading edit keeps it a continuation",
              "kindness-2" not in [c["stem"] for c in s.status()["book"]["chapters"]]
              and any(x["text"] == "Part Two, Again" for x in s.status("kindness")["chapter"]["sections"]))
        # The file moved underneath the box: the save is declined, nothing written.
        sec2 = next(x for x in s.status("kindness")["chapter"]["sections"]
                    if x["text"] == "A second paragraph of the recap.")
        cont = book / "kindness-2.md"
        cont.write_text(cont.read_text(encoding="utf-8").replace(
            "A second paragraph of the recap.", "Changed in Obsidian meanwhile."), encoding="utf-8")
        try:
            s.edit("kindness", sec2["id"], "My edit.")
            check("a save over a continuation paragraph changed on disk is declined", False)
        except LookupError as err:
            check("a save over a continuation paragraph changed on disk is declined",
                  "changed on disk" in str(err)
                  and "My edit." not in cont.read_text(encoding="utf-8"), str(err))

        gdocs.get_service = lambda *a, **k: "drive"
        gdocs.get_docs_service = lambda *a, **k: "docs"
        pushed: list = []

        def push_ok(db, manuscript, query, **kw):
            pushed.append((query, kw.get("guard")))
            return {"relpath": query, "url": f"https://d/{query}", "held": []}
        gdocs.push_doc = push_ok
        job = s.enqueue("push", stem="kindness")
        check("Push sends the chapter file and its continuation, both guarded",
              pushed == [("kindness.md", True), ("kindness-2.md", True)]
              and job["state"] == "done"
              and job["message"] == "pushed kindness.md, kindness-2.md to the Doc", str(job))

        # Only what changed goes (2026-10-26): a file whose text is what
        # was last pushed is skipped, without a call to Google.
        pushed.clear()
        import hashlib as _h
        main_text = gdocs.strip_embed_lines(normalize_markdown(
            (book / "kindness.md").read_text(encoding="utf-8")))
        meta = gdocs._mapping(s.db, s.manuscript)
        meta.setdefault("gdocs", {})["kindness.md"] = {
            "tab_id": "t1", "pushed_hash": _h.sha256(main_text.encode()).hexdigest()[:16]}
        gdocs._save_mapping(s.db, s.manuscript, meta)
        job = s.enqueue("push", stem="kindness")
        check("Push sends only the file that changed since its last push",
              pushed == [("kindness-2.md", True)]
              and job["message"] == "pushed kindness-2.md to the Doc", str((pushed, job)))
        pushed.clear()
        meta = gdocs._mapping(s.db, s.manuscript)
        meta["gdocs"]["kindness-2.md"] = {"tab_id": "t2", "pushed_hash": _h.sha256(
            gdocs.strip_embed_lines(normalize_markdown(cont.read_text(encoding="utf-8")))
            .encode()).hexdigest()[:16]}
        gdocs._save_mapping(s.db, s.manuscript, meta)
        job = s.enqueue("push", stem="kindness")
        check("Push with nothing changed sends nothing and says so",
              pushed == [] and job["state"] == "done"
              and job["message"].startswith("nothing to push"), str(job))
        meta = gdocs._mapping(s.db, s.manuscript)
        meta["gdocs"].pop("kindness.md"); meta["gdocs"].pop("kindness-2.md")
        gdocs._save_mapping(s.db, s.manuscript, meta)
        pushed.clear()

        def push_cont_changed(db, manuscript, query, **kw):
            pushed.append(query)
            if query == "kindness-2.md":
                raise gdocs.DocChanged(f"{query}: {gdocs.DOC_CHANGED}")
            return {"relpath": query, "url": f"https://d/{query}", "held": []}
        gdocs.push_doc = push_cont_changed
        job = s.enqueue("push", stem="kindness")
        check("a continuation tab changed in the Doc stops the push by name",
              job["state"] == "failed"
              and job["message"] == "kindness-2.md: did not push; doc has changed. pull first"
              and job["done"] == 1 and job["of"] == 2, str(job))

        pulled: list = []

        def pull_conflict(db, manuscript, query=None, **kw):
            pulled.append(query)
            return {"changed": [], "unchanged": [query] if query == "kindness.md" else [],
                    "conflicts": [query] if query == "kindness-2.md" else []}
        gdocs.pull_doc = pull_conflict
        job = s.enqueue("pull", stem="kindness")
        check("Pull asks for both tabs and names a two-sided continuation",
              pulled == ["kindness.md", "kindness-2.md"] and job["state"] == "done"
              and job["message"] == "the Doc matches kindness.md · changed on both sides, "
                                    "left alone: kindness-2.md (settle it on the Merge "
                                    "forms page)"
              and job.get("link") == "#Scratch/forms", str(job))

        def pull_missing(db, manuscript, query=None, **kw):
            return {"changed": [], "unchanged": [], "conflicts": [],
                    "local_ahead": [], "missing": [query]}
        gdocs.pull_doc = pull_missing
        job = s.enqueue("pull", stem="kindness")
        check("a pull that cannot find a tab fails by name, never 'matches'",
              job["state"] == "failed" and "nothing pulled for kindness.md" in job["message"]
              and "matches" not in job["message"], str(job))

        def pull_ahead(db, manuscript, query=None, **kw):
            return {"changed": [], "unchanged": [], "conflicts": [],
                    "local_ahead": [query] if query == "kindness-2.md" else [], "missing": []}
        gdocs.pull_doc = pull_ahead
        job = s.enqueue("pull", stem="kindness")
        check("a pull says when the file is ahead of the Doc",
              job["state"] == "done" and "the file is ahead of the Doc, kept: kindness-2.md" in job["message"]
              and "matches" not in job["message"], str(job))

        def pull_changed(db, manuscript, query=None, **kw):
            if query == "kindness-2.md":
                cont.write_text("## **Part Two, Again**\n\nThe Doc's wording of the recap.\n",
                                encoding="utf-8")
                return {"changed": [query], "unchanged": [], "conflicts": []}
            return {"changed": [], "unchanged": [query], "conflicts": []}
        gdocs.pull_doc = pull_changed
        job = s.enqueue("pull", stem="kindness")
        texts = [x["text"] for x in s.status("kindness")["chapter"]["sections"]]
        check("a pulled continuation re-exports, and its card shows the Doc's text",
              job["state"] == "done"
              and job["message"] == "pulled kindness-2.md · the Doc matches kindness.md"
              and "The Doc's wording of the recap." in texts, str(job))
    finally:
        gdocs.push_doc, gdocs.pull_doc, gdocs.get_service, gdocs.get_docs_service = real
        audiobook._SESSIONS.clear()
        shutil.rmtree(ws, ignore_errors=True)
        shutil.rmtree(book, ignore_errors=True)


def main_test() -> None:
    check_build_request()
    check_generation_helpers()
    check_text_rules()
    check_voice_tags()
    check_cast()
    check_config()
    check_credits_and_cover()
    check_fixture_and_hash()
    check_cli_and_refusals()
    check_elevenlabs()
    check_live_is_the_go_ahead()
    check_paid_verbs_spend_only_with_live()
    check_live_is_rejected_where_it_means_nothing()
    check_dictionary_by_default()
    check_compiled_by_for_an_outside_callers_manuscript()
    check_say()
    check_workbench()
    check_reads_as_spelled()
    check_saved_reading_reaches_the_recording()
    check_audiostation_launch()
    check_casting_filter_block()
    check_generation_plan()
    check_generation_continuity()
    check_generation()
    check_audiobook_page()
    check_audiobook_continuation_edit()
    print(f"\nAll {PASSED} checks passed.")


if __name__ == "__main__":
    _assert_offline()
    main_test()
