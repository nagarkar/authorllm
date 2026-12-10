"""Filter evals: how well a model applies a filter to a frozen text.

A CASE is a folder of the author's own material, kept outside the repo:
a frozen text, the filter it tests, and `case.toml`, which names the models
to call, the pass policy and the passages an editor changed. The policy and
the expected passages are data in the case; this file only applies them.

WHERE CASES LIVE. `AUTHORLM_FILTER_EVALS` in authorlm/.env names the root:

    <root>/filters/<name>.md        the filters under test
    <root>/<case>/case.toml         models, policy, passages
    <root>/<case>/<text>.md         the frozen text
    <root>/<case>/recordings/<model>/*.json    recorded model replies
    <root>/<case>/results/<model>.json         the last run's changes and verdict

With the variable unset the cases are skipped (one SKIP line), so a clean
checkout passes: only the scorer's own checks run, on a made-up text.

RECORD AND REPLAY. Each model runs the real filter road (`filter prelude
--native`, then `filter run --native`) in a temp workspace whose replay
cache is the case's `recordings/<model>/`. The cache key is the whole
request, so an unchanged filter, text and model replay for free.

With no flag the file is offline (it runs in tests/run_all.py): no key
reaches the client, a case whose filter, text or model changed since its
recording is one SKIP line that says so, and nothing is billed. `--live`
is the run to make after changing a filter: what is unchanged replays, what
changed is sent once and recorded. `--override` drops a model's recordings
first, so the API is called whatever the state. `--plan` calls nothing and
says, per model, whether a `--live` run would replay or call.

Run: python3 tests/test_filter_eval.py                  offline: replay only
     python3 tests/test_filter_eval.py --live           record what changed
     python3 tests/test_filter_eval.py --live --case storytelling-king --model openai/gpt-5.6-sol
     python3 tests/test_filter_eval.py --override       call the API regardless
     python3 tests/test_filter_eval.py --plan           no calls; replay or live?

Exit code. Offline, a model's verdict is reported, never an exit code: a
replayed FAIL is a finding about the model, not a defect in this checkout,
so the ordinary suite (and every consumer gate that runs it) stays green;
it exits 1 only when the scorer's own checks fail. With --live or
--override: 0 pass or skipped, 1 a case failed, 2 a case is borderline.
"""

from __future__ import annotations

import os

os.environ["AUTHORLM_CONFIG"] = "/nonexistent/authorlm-test/config.toml"
os.environ.setdefault("AUTHORLM_ENV", os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env"))

import argparse
import contextlib
import io
import json
import re
import shutil
import sys
import tempfile
import tomllib
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from authorlm import llm as _llm  # noqa: E402
from authorlm import passes  # noqa: E402
from authorlm import paths as _paths  # noqa: E402
from authorlm.cli import main  # noqa: E402

ROOT_ENV = "AUTHORLM_FILTER_EVALS"
SKIP_REASON = "A filter eval in a temp workspace; no workflow applies."
QUERY = re.compile(r"\[Suggestion: Query:(.*?)\]", re.DOTALL)
ANY_TAG = re.compile(r"\[Suggestion:.*?\]", re.DOTALL)
RULE_ID = re.compile(r"\b[A-Z]\d\b")
SENTENCE = re.compile(r"(?<=[.!?”\"])\s+")
PAIR = re.compile(r"pairs with unit (\d+)")
JOIN_TAG = "joined into the paragraph above"


# ------------------------------------------------------------------ scoring

def is_skipped(unit: str) -> bool:
    """A unit no filter may change: a heading, an illustration or image
    line, a scene-break mark."""
    return unit.lstrip().startswith(("#", "[", "![", "---", "***"))


def _story(text: str) -> str:
    return ANY_TAG.sub("", text)


def _longest_sentence(text: str) -> int:
    return max((len(s.split()) for s in SENTENCE.split(text)), default=0)


def score(case: dict, units: list[str], edits: list[dict]) -> dict:
    """Apply `case["policy"]` to one model's changes. `edits` are the
    validated replacements: `{"n", "new", "why", "ref"}`."""
    policy, passages = case["policy"], case.get("passage", [])
    rep = {e["n"]: e for e in edits}
    old = lambda n: units[n - 1]  # noqa: E731
    wanted = [p for p in passages if p.get("wanted")]
    rows, addressed, matched, core_missed = [], 0, 0, []
    for p in wanted:
        hits = [rep[n] for n in p["units"] if n in rep]
        used = {r for h in hits for r in RULE_ID.findall(h.get("ref") or "")}
        hit, match = bool(hits), bool(used & set(p["rules"]))
        addressed += hit
        matched += match
        if p.get("core") and not match:
            core_missed.append(p["name"])
        rows.append({"passage": p["name"], "units": p["units"],
                     "expected": p["rules"], "used": sorted(used),
                     "result": "match" if match else
                               "other rule" if hit else "missed"})
    editor_units = {n for p in passages for n in p["units"]}
    extra = sorted(n for n in rep if n not in editor_units)
    judged = [n for n, u in enumerate(units, 1) if not is_skipped(u)]

    limit = policy["max_sentence_words"]
    long_sentences = [n for n, e in rep.items()
                      if _longest_sentence(_story(e["new"]))
                      > max(limit, _longest_sentence(old(n)))]
    # A join brings the second paragraph's words into the first, so a
    # semicolon is new only if the story as a whole gained one.
    semis_before = sum(old(n).count(";") for n in rep)
    semis_after = sum(_story(e["new"]).count(";") for e in rep.values()
                      if JOIN_TAG not in e["new"])
    queries = {n: QUERY.findall(e["new"]) for n, e in rep.items()}
    bad_queries = sorted(
        n for n, qs in queries.items()
        if len(qs) > policy["max_queries_per_unit"]
        or any(len(q.split()) > policy["max_query_words"] for q in qs))
    banned = sorted((n, b) for n, e in rep.items() for b in policy["banned"]
                    if b in _story(e["new"]) and b not in old(n))
    half_pairs = []
    for n, e in rep.items():
        m = PAIR.search(e.get("why") or "")
        if m and not (int(m.group(1)) in rep and re.search(
                rf"pairs with unit {n}\b",
                rep[int(m.group(1))].get("why") or "")):
            half_pairs.append(n)

    total = len(wanted)
    need_a = policy["min_addressed"] * total
    need_c = policy["min_comparable"] * total
    share = len(rep) / max(1, len(judged))
    checks = [
        ("sentence length", not long_sentences, long_sentences),
        ("no new semicolon", policy["allow_new_semicolons"]
         or semis_after <= semis_before, ""),
        ("no skipped unit changed",
         not [n for n in rep if is_skipped(old(n))],
         [n for n in rep if is_skipped(old(n))]),
        ("queries within limits", not bad_queries, bad_queries),
        ("no banned wording", not banned, banned),
        ("paired changes complete", not policy["pairs_must_be_complete"]
         or not half_pairs, sorted(half_pairs)),
        (f"addressed {addressed}/{total} (need {policy['min_addressed']:.0%})",
         addressed >= need_a, ""),
        (f"comparable rule {matched}/{total} "
         f"(need {policy['min_comparable']:.0%})", matched >= need_c, ""),
        ("every core passage matched", not policy["core_must_match"]
         or not core_missed, core_missed),
        (f"changes where the editor changed nothing: {len(extra)} (max "
         f"{policy['max_changes_where_editor_changed_nothing']})",
         len(extra) <= policy["max_changes_where_editor_changed_nothing"],
         extra),
        (f"units changed {len(rep)}/{len(judged)} (max "
         f"{policy['max_share_of_units_changed']:.0%})",
         share <= policy["max_share_of_units_changed"], ""),
    ]
    failed = [name for name, ok, _ in checks if not ok]
    margin = policy.get("borderline_margin", 0)
    only_coverage = failed and all(
        f.startswith(("addressed", "comparable")) for f in failed)
    borderline = bool(only_coverage and addressed >= need_a - margin
                      and matched >= need_c - margin)
    verdict = ("pass" if not failed else
               "borderline" if borderline else "fail")
    return {"verdict": verdict, "checks": checks, "rows": rows,
            "changed": len(rep), "addressed": addressed, "matched": matched,
            "wanted": total}


def print_score(result: dict) -> None:
    for row in result["rows"]:
        if row["result"] != "match":
            print(f"    {row['result']:10} {row['passage'][:44]:46} "
                  f"wanted {','.join(row['expected'])}; used "
                  f"{','.join(row['used']) or '-'}")
    for name, ok, detail in result["checks"]:
        print(f"  [{'ok' if ok else 'FAIL'}] {name}"
              + (f" — {detail}" if detail and not ok else ""))


# ------------------------------------------------------------ the live road

def _run(workspace: Path, *argv: str) -> str:
    buffer = io.StringIO()
    stdin, sys.stdin = sys.stdin, io.StringIO("")   # prelude reads stdin
    try:
        with contextlib.redirect_stdout(buffer):
            main(["--workspace", str(workspace), *argv])
    except SystemExit as err:
        if err.code not in (0, None):
            raise RuntimeError(f"{' '.join(argv)}: {err.code}\n"
                               f"{buffer.getvalue()[-2000:]}") from None
    finally:
        sys.stdin = stdin
    return buffer.getvalue()


def slug(model: str) -> str:
    return re.sub(r"[^a-z0-9.]+", "-", model.lower()).strip("-")


def run_model(root: Path, case_dir: Path, case: dict, model: str) -> dict:
    """One model over one case, through the real filter road. Returns
    `{"units", "edits", "usage"}`. A missing recording with no key raises
    `llm.ReplayMiss`."""
    spec = case["case"]
    cache = case_dir / "recordings" / slug(model)
    cache.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix="authorlm-filter-eval-"))
    saved = os.environ["AUTHORLM_CONFIG"]
    try:
        ws, ms = tmp / "ws", tmp / "ws" / "manuscript"
        (ms / "_filters").mkdir(parents=True)
        text = (case_dir / spec["text"]).read_text("utf-8")
        (ms / "text.md").write_text(text, "utf-8")
        name = spec["filter"]
        shutil.copy(root / "filters" / f"{name}.md",
                    ms / "_filters" / f"{name}.md")
        if spec.get("profiles"):
            shutil.copytree(case_dir / spec["profiles"], ms / "_profiles")
        (ws / ".authorlm").mkdir()
        config = ws / ".authorlm" / "config.toml"
        config.write_text(
            "[llm]\nenabled = true\n"
            f'model = "{model}"\ncache_dir = "{cache}"\n'
            f'\n[filtering]\nmodel = "{model}"\n'
            f"max_tokens = {int(spec.get('max_tokens', 16000))}\n"
            "timeout_seconds = 900\n", "utf-8")
        os.environ["AUTHORLM_CONFIG"] = str(config)
        _run(ws, "init", "--name", "eval", "--path", str(ms))
        misses = len(_llm.REPLAY_MISSES)
        try:
            _run(ws, "filter", "prelude", name, "text.md", "--native",
                 "--skip-reason", SKIP_REASON)
            out = _run(ws, "filter", "run", name, "text.md", "--native",
                       "--skip-reason", SKIP_REASON)
        except Exception:
            if len(_llm.REPLAY_MISSES) > misses:
                raise _llm.ReplayMiss(_llm.REPLAY_MISSES[-1]) from None
            raise
        if len(_llm.REPLAY_MISSES) > misses:
            raise _llm.ReplayMiss(_llm.REPLAY_MISSES[-1])
        body = out[out.index("{\n"):out.rindex("\n}") + 2]
        usage = next((line.strip() for line in out.splitlines()
                      if "replayed" in line or "live call" in line), "")
        return {"units": passes.paragraphs_of(text),
                "edits": json.loads(body)["units"], "usage": usage}
    finally:
        os.environ["AUTHORLM_CONFIG"] = saved
        shutil.rmtree(tmp, ignore_errors=True)


def eval_case(root: Path, case_dir: Path, only_model: str | None,
              override: bool, plan: bool) -> list[tuple[str, str]]:
    case = tomllib.loads((case_dir / "case.toml").read_text("utf-8"))
    outcomes = []
    for model in case["case"]["models"]:
        if only_model and model != only_model:
            continue
        label = f"{case_dir.name} · {model}"
        print(f"\n-- {label} --")
        cache = case_dir / "recordings" / slug(model)
        backup = None
        if override and not plan and cache.exists():
            backup = Path(tempfile.mkdtemp(prefix="authorlm-eval-backup-"))
            shutil.move(str(cache), str(backup / "recordings"))
        try:
            ran = run_model(root, case_dir, case, model)
        except _llm.ReplayMiss as miss:
            if plan:
                print(f"  PLAN: no recording for this filter, text and "
                      f"model ({miss}); a run would call the API.")
                outcomes.append((label, "would call"))
            else:
                print(f"SKIP: {label} — the filter, text or model changed "
                      f"since the last recording (or none was made, or "
                      f"{model} has no key); run with --live to record.")
                outcomes.append((label, "skipped"))
            continue
        except Exception:
            if backup:                       # a failed call keeps the old
                shutil.rmtree(cache, ignore_errors=True)
                shutil.move(str(backup / "recordings"), str(cache))
            raise
        result = score(case, ran["units"], ran["edits"])
        print(f"  {ran['usage']}")
        if plan:
            print(f"  PLAN: recordings exist; a run replays them for free "
                  f"(last verdict: {result['verdict']}).")
            outcomes.append((label, "would replay"))
            continue
        print_score(result)
        print(f"  RESULT: {result['verdict'].upper()}")
        results = case_dir / "results"
        results.mkdir(exist_ok=True)
        (results / f"{slug(model)}.json").write_text(json.dumps(
            {"model": model, "verdict": result["verdict"],
             "checks": [[n, ok, str(d)] for n, ok, d in result["checks"]],
             "rows": result["rows"], "edits": ran["edits"]},
            indent=1, ensure_ascii=False), "utf-8")
        outcomes.append((label, result["verdict"]))
    return outcomes


# -------------------------------------------------- the scorer's own checks

def check(label: str, cond: bool, detail: object = "") -> None:
    print(f"  [{'ok' if cond else 'FAIL'}] {label}"
          + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        raise AssertionError(label)


def test_scorer() -> None:
    """The policy applied to a made-up text, with no model and no case."""
    units = ["# Title",
             "The fox said hello, and he bowed.",
             "The crow was angry. It flew off.",
             "Rain fell. Rain fell. Rain fell.",
             "The fox waited.",
             "Then he spoke again."]
    case = {"policy": {
        "max_sentence_words": 25, "allow_new_semicolons": False,
        "max_queries_per_unit": 2, "max_query_words": 25,
        "banned": ["clinched"], "pairs_must_be_complete": True,
        "min_addressed": 0.8, "min_comparable": 0.5, "core_must_match": True,
        "max_changes_where_editor_changed_nothing": 0,
        "max_share_of_units_changed": 1.0, "borderline_margin": 1},
        "passage": [
            {"name": "1. bow", "units": [2], "rules": ["D1"], "wanted": True,
             "core": True},
            {"name": "2. anger", "units": [3], "rules": ["T2"],
             "wanted": True},
            {"name": "3. wait", "units": [5, 6], "rules": ["P1"],
             "wanted": True},
            {"name": "4. rain", "units": [4], "rules": [], "wanted": False},
        ]}
    good = [
        {"n": 2, "new": "The fox bowed. “Hello.”", "ref": "D1, D2",
         "why": "beat"},
        {"n": 3, "new": "The crow was angry. [Suggestion: Query: show it? "
                        "e.g. The crow stamped.] It flew off.",
         "ref": "T2", "why": "body"},
        {"n": 5, "new": "The fox waited. Then he spoke again.", "ref": "P1",
         "why": "one turn; pairs with unit 6: accept both or neither"},
        {"n": 6, "new": "[Suggestion: Query: joined into the paragraph "
                        "above; if you accepted that, delete this "
                        "paragraph.] Then he spoke again.", "ref": "P1",
         "why": "pairs with unit 5: accept both or neither"},
    ]
    r = score(case, units, good)
    check("a run that answers every wanted passage passes",
          r["verdict"] == "pass", r["checks"])
    r = score(case, units, good[:2])
    check("one passage short of the coverage line is borderline",
          r["verdict"] == "borderline", r["checks"])
    r = score(case, units, good[1:])
    check("a missed core passage fails outright", r["verdict"] == "fail")
    r = score(case, units, good[:3])
    check("half a paired change fails", r["verdict"] == "fail"
          and not dict((n, ok) for n, ok, _ in r["checks"])
          ["paired changes complete"])
    bad = [dict(good[0], new="The fox bowed; “Hello.”")] + good[1:]
    check("a new semicolon fails",
          score(case, units, bad)["verdict"] == "fail")
    bad = [dict(good[0], new="The fox clinched. “Hello.”")] + good[1:]
    check("a banned wording fails",
          score(case, units, bad)["verdict"] == "fail")
    bad = good + [{"n": 1, "new": "# New title", "ref": "T6", "why": ""}]
    check("a changed heading fails",
          score(case, units, bad)["verdict"] == "fail")
    bad = [dict(good[0], new="The fox " + "bowed and " * 14 + "spoke.")] \
        + good[1:]
    check("a sentence over the word limit fails",
          score(case, units, bad)["verdict"] == "fail")
    bad = good + [{"n": 4, "new": "Rain fell.", "ref": "T6", "why": ""}]
    check("a change at a passage marked not wanted is not held against "
          "the run, and is not a change where the editor changed nothing",
          score(case, units, bad)["verdict"] == "pass")
    tight = {**case, "policy": {**case["policy"],
                                "max_share_of_units_changed": 0.5}}
    check("changing more of the text than the policy allows fails",
          score(tight, units, good)["verdict"] == "fail")


def main_test() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--case")
    parser.add_argument("--model")
    parser.add_argument("--live", action="store_true",
                        help="call the API for what has no recording")
    parser.add_argument("--override", action="store_true",
                        help="drop the recordings and call the API")
    parser.add_argument("--plan", action="store_true",
                        help="no calls: would each model replay or call?")
    args = parser.parse_args()

    print("test_scorer:")
    test_scorer()

    _paths.load_env()
    root_text = os.environ.get(ROOT_ENV, "").strip()
    if not root_text:
        print(f"SKIP: filter eval cases — {ROOT_ENV} is not set in "
              f"{_paths.env_path()}.")
        print("ALL CHECKS PASSED")
        return 0
    root = Path(root_text).expanduser()
    cases = sorted(p.parent for p in root.glob("*/case.toml")
                   if not args.case or p.parent.name == args.case)
    if not cases:
        print(f"SKIP: filter eval cases — none under {root}"
              + (f" named {args.case}" if args.case else "") + ".")
        print("ALL CHECKS PASSED")
        return 0
    if args.plan or not (args.live or args.override):
        # No key reaches the client, so a missing recording is a
        # ReplayMiss and nothing can be billed.
        os.environ["AUTHORLM_ENV"] = "/nonexistent/authorlm-test/.env"
        for var in [v for v in os.environ if v.endswith("_API_KEY")]:
            del os.environ[var]
    outcomes = []
    for case_dir in cases:
        outcomes += eval_case(root, case_dir, args.model, args.override,
                              args.plan)
    print()
    for label, verdict in outcomes:
        print(f"{verdict.upper():12} {label}")
    if not (args.live or args.override):
        print("ALL CHECKS PASSED (offline: verdicts are reported, not "
              "enforced; run with --live after changing a filter)")
        return 0
    if any(v == "fail" for _, v in outcomes):
        return 1
    if any(v == "borderline" for _, v in outcomes):
        print("BORDERLINE: run again with --override; a second miss is a "
              "failure.")
        return 2
    print("ALL CHECKS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main_test())
