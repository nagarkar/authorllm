"""The page side of paragraph comments (`web/audiobook/src/commentThreads.ts`,
run under node with a fake browser).

Owner, 2026-12-15: a comment or question on any paragraph, answered by an
agent; and the owner's rule that every choice on a page survives a reload.
These checks pin:
- a half-typed comment, the paragraph and the thread it is on come back
  after a reload (browser storage), and Send or Cancel clears them;
- threads are painted under the paragraph they are on now, and a thread
  whose paragraph was reworded goes to the top of the chapter;
- an open box follows its thread when an edit gives the paragraph a new id;
- the page asks often while an answer is on its way and seldom otherwise,
  and notices the answers that arrived between two reads;
- the Merge forms link names the file's tab;
- a dismissed thread (owner, 2026-12-16: "add a way to dismiss a thread")
  leaves its paragraph and the card's count and is listed apart, and
  whether that list is open survives a reload.
The node part is skipped when node is absent.
Run: python3 tests/test_para_comments_page.py
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
SRC = ROOT / "web" / "audiobook" / "src" / "commentThreads.ts"
PASSED = 0

HARNESS = r"""
const store = new Map();
globalThis.localStorage = { getItem: k => store.has(k) ? store.get(k) : null,
  setItem: (k, v) => store.set(k, String(v)), removeItem: k => store.delete(k) };
const P = await import(SRC);
const out = {};
const a = "a".repeat(32), b = "b".repeat(32), c = "c".repeat(32);
P.saveCommentDraft("Course", "04-verbs", { id: a, thread: "", text: "Why this ve" });
out.draft = P.loadCommentDraft("Course", "04-verbs");
out.otherChapter = P.loadCommentDraft("Course", "05-adverbs");
out.keys = [...store.keys()];
P.saveCommentDraft("Course", "04-verbs", { id: a, thread: "pc-1", text: "And then?" });
out.reply = P.loadCommentDraft("Course", "04-verbs");
P.saveCommentDraft("Course", "04-verbs", null);
out.cleared = P.loadCommentDraft("Course", "04-verbs");
store.set("authorlm.commentDraft.Course.broken", "{not json");
out.broken = P.loadCommentDraft("Course", "broken");
const T = (t) => ({ dismissedAt: null, formWaiting: false, lgtm: null, ...t });
const item = (id, state, extra = {}) => ({ id, state, comment: "q", progress: {}, elapsed: 12.4, applied: null, ...extra });
const threads = [
  T({ id: "pc-1", sectionId: a, found: "id", paragraphText: "A", items: [item("pc-1", "done")] }),
  T({ id: "pc-2", sectionId: a, found: "id", paragraphText: "A", items: [item("pc-2", "running")] }),
  T({ id: "pc-3", sectionId: null, found: "earlier", paragraphText: "Old words", items: [item("pc-3", "done")] }),
  T({ id: "pc-4", sectionId: c, found: "place", paragraphText: "C", items: [item("pc-4", "done")] }),
];
const g = P.groupThreads(threads, [a, b]);
out.underA = g.bySection[a].map(t => t.id);
out.underB = g.bySection[b] || null;
out.earlier = g.earlier.map(t => t.id);
out.targetSame = P.draftTarget({ id: a, thread: "", text: "x" }, threads, [a, b]);
out.targetMoved = P.draftTarget({ id: "old", thread: "pc-1", text: "x" }, threads, [a, b]);
out.targetGone = P.draftTarget({ id: "old", thread: "", text: "x" }, threads, [a, b]);
out.targetNone = P.draftTarget(null, threads, [a, b]);
out.pollBusy = P.pollMs(1); out.pollIdle = P.pollMs(0);
const before = { threads };
const after = { threads: [threads[0], { ...threads[1], items: [item("pc-2", "done", { applied: { old: "o", new: "n" } })] }, threads[2], threads[3]] };
out.settled = P.settled(before, after).map(i => [i.id, !!i.applied]);
out.settledFirstRead = P.settled(null, after).length;
out.formsFile = P.formsFile("#Course/forms:04-strong%20verbs.md");
out.formsNone = P.formsFile("#Course/forms");
out.waiting = P.waitingLine(item("x", "running", { progress: { requests: 3 } }));
out.waitingOne = P.waitingLine(item("x", "running", { progress: { requests: 1 } }));
out.estimate = P.estimateLine({ engine: "openai-api", model: "m", input: 41234, output: 800, dollars: 0.0623, why: "" });
out.estimateUnknown = P.estimateLine({ engine: "openai-api", model: "", input: 10, output: 800, dollars: null, why: "no model named" });
const withGone = [...threads,
  T({ id: "pc-5", sectionId: a, found: "id", paragraphText: "A", dismissedAt: "2026-12-16T10:00:00Z", items: [item("pc-5", "done"), item("pc-6", "done")] }),
  T({ id: "pc-7", sectionId: null, found: "earlier", paragraphText: "Gone", dismissedAt: "2026-12-16T11:00:00Z", formWaiting: true, items: [item("pc-7", "failed")] }),
];
const gd = P.groupThreads(withGone, [a, b]);
out.dUnderA = gd.bySection[a].map(t => t.id);
out.dEarlier = gd.earlier.map(t => t.id);
out.dismissed = gd.dismissed.map(t => t.id);
out.noneDismissed = g.dismissed.length;
out.count = [P.commentCount(gd.bySection[a]), P.commentCount(gd.bySection[b]), P.commentCount(g.bySection[a])];
out.canDismiss = [P.canDismiss(threads[0]), P.canDismiss(threads[1]), P.canDismiss(withGone[5])];
out.where = [P.dismissedWhere(withGone[4], [b, a]), P.dismissedWhere(withGone[5], [b, a])];
out.openDefault = P.loadDismissedOpen("Course", "04-verbs");
P.saveDismissedOpen("Course", "04-verbs", true);
out.openKept = [P.loadDismissedOpen("Course", "04-verbs"), P.loadDismissedOpen("Course", "05-adverbs"), store.get("authorlm.dismissedOpen.Course.04-verbs")];
P.saveDismissedOpen("Course", "04-verbs", false);
out.openClosed = [P.loadDismissedOpen("Course", "04-verbs"), store.has("authorlm.dismissedOpen.Course.04-verbs")];
out.lines = [P.dismissedLine(""), P.dismissedLine("This thread's form is still waiting on the Merge forms page; it stays there.")];
const F = (t, state = "done") => T({ id: "pc-8", sectionId: a, items: [item("pc-8", state)], formWaiting: true, ...t });
out.canLgtm = [F({}), F({ formWaiting: false }), F({}, "running"), F({ lgtm: { state: "merging", why: "" } }),
  F({ lgtm: { state: "held", why: "" } }), F({ lgtm: { state: "stopped", why: "x" } })].map(P.canLgtm);
out.lgtmLines = ["merging", "held", "landed"].map(state => P.lgtmLine({ state, why: "" }));
out.lgtmStopped = P.lgtmLine({ state: "stopped", why: "it changed." });
out.formLines = [P.formLine(F({})), P.formLine(F({ formWaiting: false })), P.formLine(F({ lgtm: { state: "held", why: "" } })), P.formLine(F({ lgtm: { state: "stopped", why: "x" } }))];
const L = state => ({ threads: [F({ lgtm: { state, why: "" } })] });
out.landed = [P.landed(L("merging"), L("landed")), P.landed(L("landed"), L("landed")), P.landed(L("merging"), L("held")), P.landed(null, L("landed")), P.landed(L("held"), L("landed")), P.landed({ threads: [F({})] }, L("landed"))];
console.log(JSON.stringify(out));
"""


def check(label: str, condition: bool, context: object = "") -> None:
    global PASSED
    assert condition, f"FAIL: {label}\n{context}"
    PASSED += 1
    print(f"  ok: {label}")


def main() -> None:
    if not shutil.which("node"):
        print("  skipped: node is not installed")
        return
    script = "const SRC = " + json.dumps(str(SRC)) + ";\n" + HARNESS
    done = subprocess.run(["node", "--experimental-strip-types", "--no-warnings",
                           "--input-type=module", "-e", script],
                          capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    r = json.loads(done.stdout)
    a, c = "a" * 32, "c" * 32
    check("a half-typed comment comes back after a reload, on its paragraph",
          r["draft"] == {"id": a, "thread": "", "text": "Why this ve"}, r["draft"])
    check("it belongs to one chapter", r["otherChapter"] is None)
    check("the storage key is the one the code comment names",
          r["keys"] == ["authorlm.commentDraft.Course.04-verbs"], r["keys"])
    check("a half-typed reply remembers its thread",
          r["reply"] == {"id": a, "thread": "pc-1", "text": "And then?"}, r["reply"])
    check("Send or Cancel clears it", r["cleared"] is None)
    check("a damaged stored value reads as nothing", r["broken"] is None)
    check("threads are painted under the paragraph they are on, oldest first",
          r["underA"] == ["pc-1", "pc-2"] and r["underB"] is None, r)
    check("a thread on an earlier wording, or on a paragraph the page does not "
          "have yet, goes to the top of the chapter",
          r["earlier"] == ["pc-3", "pc-4"], r["earlier"])
    check("the open box stays on its paragraph", r["targetSame"] == a)
    check("the open box follows its thread to the paragraph's new id",
          r["targetMoved"] == a, r["targetMoved"])
    check("a box whose paragraph is gone has no card",
          r["targetGone"] is None and r["targetNone"] is None)
    check("the page asks every 2 s while an answer is on its way, every 20 s otherwise",
          r["pollBusy"] == 2000 and r["pollIdle"] == 20000)
    check("an answer that arrived between two reads is noticed, with its edit",
          r["settled"] == [["pc-2", True]] and r["settledFirstRead"] == 0, r["settled"])
    check("the Merge forms link names the file's tab",
          r["formsFile"] == "04-strong verbs.md" and r["formsNone"] == "")
    check("the waiting line says how long and how many reads",
          r["waiting"] == "The agent is answering… 12 s · 3 reads"
          and r["waitingOne"].endswith("1 read"), r["waiting"])
    check("a billed engine's estimate is said in dollars before sending",
          "billed: about $0.062 for about 41,234 tokens in. Send it?" in r["estimate"]
          and "cost unknown (no model named)" in r["estimateUnknown"], r["estimate"])
    check("a dismissed thread is under no paragraph and not with the earlier ones",
          r["dUnderA"] == ["pc-1", "pc-2"] and r["dEarlier"] == ["pc-3", "pc-4"], r)
    check("dismissed threads are listed apart, the latest dismissal first",
          r["dismissed"] == ["pc-7", "pc-5"] and r["noneDismissed"] == 0, r["dismissed"])
    check("the card's Comment count leaves dismissed threads out",
          r["count"] == [2, 0, 2], r["count"])
    check("a thread whose answer is on its way cannot be dismissed; a failed one can",
          r["canDismiss"] == [True, False, True], r["canDismiss"])
    check("the Dismissed list says where each thread sat",
          r["where"] == ["¶ 2", "an earlier wording"], r["where"])
    check("the Dismissed list is closed by default", r["openDefault"] is False)
    check("opened, it is open after a reload, for that chapter only (browser storage)",
          r["openKept"] == [True, False, "1"], r["openKept"])
    check("closed again, the stored value is gone", r["openClosed"] == [False, False])
    check("the line left behind says the thread was dismissed, and that a waiting form stays",
          r["lines"][0] == "Thread dismissed." and r["lines"][1].startswith("Thread dismissed. ")
          and "Merge forms" in r["lines"][1], r["lines"])
    check("LGTM shows only when a form waits: not with none, nor while an answer or its "
          "merge is on its way, nor once accepted; again after a merge that stopped",
          r["canLgtm"] == [True, False, False, False, False, True], r["canLgtm"])
    check("the line left behind says the change is merging, held for the others, or merged",
          "Merging" in r["lgtmLines"][0] and "other forms" in r["lgtmLines"][1]
          and "merged" in r["lgtmLines"][2]
          and all("Thread closed." in x for x in r["lgtmLines"]), r["lgtmLines"])
    check("a form that landed between two reads has the chapter read again, once",
          r["landed"] == [True, False, False, False, True, True], r["landed"])
    check("a merge that stopped says why", r["lgtmStopped"] == "Accepted, but not merged: it changed.")
    check("an answer says its form waits only while it does",
          r["formLines"][0] == "" and "settled" in r["formLines"][1]
          and r["formLines"][2].startswith("Accepted") and r["formLines"][3] == "", r["formLines"])
    print(f"\nAll {PASSED} checks passed.")


if __name__ == "__main__":
    main()
