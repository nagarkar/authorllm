import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { Transport } from "./transport";
import { recall, remember } from "./remember";

// The Lint view of the Filters page. Mirrors lint_page.dispatch
// (authorlm/lint_page.py), reached as the lint.* methods of /api/runs.
// Lint is deterministic and free: Run lints the ticked tabs on the server at
// once. Counts per rule come first; the rare rules, ruled one by one, come
// ahead of the bulk ones (owner's ask of 2026-11-25). A fix goes straight
// into the text and the tab (pull, edit, guarded push); no form is made.
//
// One by one, each Apply writes the file at once (lint.apply with `hold`):
// nothing waits in the browser. The tab's Doc push waits until the tab's
// last one-by-one finding is ruled (applied, marked legitimate, a word
// accepted; Skip is not a ruling), then runs once (lint.push); until then a
// line says how many fixes the file is ahead of its tab, with "Push to the
// Doc now". The owner (2026-11-28): "I think when the last fix is either
// applied or rejected, um, then you can do a doc pull, push, or
// reconciliation at that point. But I think we should save the changes I
// make when I hit apply to individual lint findings, because I don't want
// to lose that information if I reload the page."
//
// Apply writes the file and returns; the tab's Doc side runs on the server
// in the background (lint_page._Road), so no button waits on another: each
// card has its own "Applying…" and its own outcome, and each tab's sync
// state (queued, syncing, in the Doc, not in the Doc: why) is read from
// lint.status while anything is on its way (the owner's report of
// 2026-11-25: "other changes cannot be applied on other paragraphs or other
// tabs until one change is accepted").
//
// Where each choice lives (the owner's rule of 2026-11-21: "each choice I
// make ... survives a reload"):
//   URL hash      the rule and tab the findings are narrowed to
//                 (#<manuscript>/runs:lint[:<rule>[:<file>]], kept by
//                 App.tsx through onFilter): it names what is being looked
//                 at, so it is worth a bookmark or a link.
//   localStorage  per manuscript: the ticked tabs (shared with Filters and
//                 lenses, the same saved ticks), the ticked rules, the place
//                 in the one-by-one list (the finding's id): personal
//                 working state, of no use in a shared link. The old queue
//                 of accepted fixes (`.queued`) is only read, once, to offer
//                 the fixes it still holds, then cleared. The last run's tabs and rules are
//                 kept too, so a reload runs lint again and lands on the
//                 same finding.
// Embedded in a workflow's lint step (`scope`, the instance's essay), the
// view lints that one file with every rule ticked by default; its ticked
// rules, its place and its last run are kept under the
// essay's own key (authorlm.wf.lint.<manuscript>.<file>) so the Filters
// page's choices and the step's do not overwrite each other.
//   not kept      each card's last outcome and the fixes applied since the
//                 last run (hidden from the list): results, not choices; a
//                 reload's lint run reads the files, which hold the fixes,
//                 and the log and the tabs' Doc state come from the server.
const PROOF = ["spelling", "doubled-word", "spelling-variant", "quote-style", "dash-form", "footnote", "link-tracking", "banned-word"];
const STYLE = ["what-opener", "this-not-that", "term-in-definition", "em-dash-stack", "em-dash", "long-sentence",
  "reading-grade", "overlap", "redefinition", "italic-term"];
const WORDS: Record<string, string> = {
  "spelling": "Spelling", "doubled-word": "Doubled words", "unbalanced-quotes": "Unbalanced quote marks",
  "footnote": "Footnotes", "banned-word": "Banned words", "em-dash-stack": "Stacked em-dashes",
  "spelling-variant": "Spelling variant", "quote-style": "Quote style", "dash-form": "Dash form", "link-tracking": "Tracking tags in links",
  "em-dash": "Em-dash warnings",
};
const ruleName = (r: string) => WORDS[r] || r.replace(/-/g, " ");
// The fix a bulk rule's Apply sends (lint_page.FIX_KINDS).
const bulkKind = (r: string): "curl" | "dash" | "untrack" => r === "quote-style" ? "curl" : r === "dash-form" ? "dash" : "untrack";

interface Finding {
  id: string; rule: string; file: string; code: string; severity: string; quote: string; message: string; ref: string;
  line?: number; paragraph?: string; heading?: string; word?: string; suggestions?: string[]; uses?: number; to?: string | null;
  suggested?: string; style?: string | null;
}
interface Group { rule: string; count: number; act: "one" | "bulk" | "count"; ignored: number; findings: Finding[]; note?: string }
interface RunResult {
  files: string[]; groups: Group[]; counts: Record<string, number>; ignored: Record<string, number>;
  quote_laws: Record<string, { id: string; statement: string }>; ignore_file: string; accepted_file: string; error?: string;
  held?: Record<string, string>;
}
interface Fix { id?: string; kind: "curl" | "dash" | "untrack" | "word" | "paragraph"; file: string; rule: string; word?: string; to?: string; old?: string; new?: string; line?: number }
interface Segment { op: "equal" | "delete" | "insert"; text: string }
interface Preview { count: number; files: Record<string, number>; pairs: { file: string; line: number; heading?: string; segments: Segment[] }[]; error?: string }
interface Choice { kept: string; other: string; fix: Fix }
interface TabOut { file: string; applied: string[]; accepted?: string[]; blocked: { id: string; reason: string; choice?: Choice }[]; doc?: string; restaged: number; warnings: string[]; message: string }
interface Applied { batch: string; tabs: TabOut[]; applied: number; accepted?: number; blocked: number; error?: string }
interface LogRow { id: string; file: string; rule: string; line: number; before_text: string; after_text: string; pushed: number; undone_at: string | null; created_at: string; segments: Segment[]; doc: string; reason: string }
interface FixState { state: string; reason: string }
interface SyncTab { state: string; reason: string; at: string; waiting: number; fixes: Record<string, FixState>; ahead?: number }
interface SyncStatus { tabs: Record<string, SyncTab>; busy: boolean }
interface Batch { batch: string; at: string; changes: LogRow[] }
interface TabInfo { file: string; title: string; checked_out: boolean; url: string | null; owner_edits?: string | null }

const readJSON = <T,>(key: string, fallback: T): T => {
  try { const v = JSON.parse(recall(key) || "null"); return v == null ? fallback : v as T; } catch { return fallback; }
};
const short = (f: string) => f.replace(/\.md$/, "");

// Where a tab (or one fix in it) stands with the Doc, in words, and the
// button that settles it when it is stuck.
const docWords = (t: SyncTab | undefined, fix?: FixState): { text: string; bad: boolean; again?: "push" | "retry" } => {
  const st = fix?.state || t?.state || "";
  const why = (fix?.state ? fix.reason : "") || t?.reason || "";
  if (st === "pending") return { text: "in the file; its Doc tab gets it when the tab's last finding is ruled", bad: false };
  if (st === "queued") return { text: "Doc: queued", bad: false };
  if (st === "deferred") return { text: "Doc: waits for the tab's sync now running", bad: false };
  if (st === "syncing") return { text: "Doc: syncing…", bad: false };
  if (st === "in-doc") return { text: "in the Doc", bad: false };
  if (st === "in-file") return { text: "the file has no tab", bad: false };
  if (st === "held") return { text: `not in the Doc: ${why}`, bad: true, again: "push" };
  if (st === "withdrawn") return { text: `not applied, the file is as it was: ${why}`, bad: true, again: "retry" };
  return { text: "", bad: false };
};
const rowWords = (r: LogRow) => r.doc === "in-doc" ? " · in the Doc" : r.doc === "queued" ? " · on its way to the Doc"
  : r.doc === "pending" ? " · in the file, not yet in the Doc"
  : r.doc === "held" ? ` · not in the Doc: ${r.reason}` : r.doc === "withdrawn" ? ` · not applied (the file was put back): ${r.reason}` : "";

// A changed paragraph as one line: what goes struck through, what comes
// marked; long unchanged stretches are cut to their ends.
function Diff({ segments }: { segments: Segment[] }) {
  return <p className="lint-diff">{segments.map((s, i) => {
    if (s.op === "delete") return <del key={i}>{s.text}</del>;
    if (s.op === "insert") return <ins key={i}>{s.text}</ins>;
    const t = s.text.length > 90 ? `${i ? s.text.slice(0, 40) : ""}…${i < segments.length - 1 ? s.text.slice(-40) : ""}` : s.text;
    return <span key={i}>{t}</span>;
  })}</p>;
}

// The quoted words, found in the paragraph across its line breaks and
// spacing: [before, the words, after], or null when they are not in it.
const quoteIn = (paragraph: string, quote: string): [string, string, string] | null => {
  // A cut quote is marked with "…" at either end (proof.py, lint.py).
  const words = quote.replace(/^\s*…|…\s*$/g, "").trim().split(/\s+/).filter(Boolean);
  if (!words.length) return null;
  const esc = words.map(w => w.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")).join("\\s+");
  const m = new RegExp(esc).exec(paragraph);
  return m ? [paragraph.slice(0, m.index), m[0], paragraph.slice(m.index + m[0].length)] : null;
};

// A section heading as words: the essay's headings carry Markdown emphasis
// ("## **The Common Thread**"), which the page never shows raw.
export const plainHeading = (h: string) => h.replace(/^#+\s*/, "").replace(/(\*\*|__|\*|`)/g, "").trim();

// Where a finding is: its section and the paragraph, the quoted words
// marked (the owner's report of 2026-11-28: lint "doesn't tell me where
// the errors exist").
function Where({ f }: { f: Pick<Finding, "file" | "rule" | "ref" | "line" | "heading" | "paragraph" | "quote" | "word"> }) {
  let hit = f.paragraph ? quoteIn(f.paragraph, f.quote) : null;
  // A misspelt word or a doubled pair is quoted with its sentence: mark
  // the words themselves.
  const words = f.word || (f.rule === "doubled-word" ? f.ref : "");
  const inner = hit && words ? quoteIn(hit[1], words) : null;
  if (hit && inner) hit = [hit[0] + inner[0], inner[1], inner[2] + hit[2]];
  return <div className="lint-where">
    <div className="muted lint-place">{f.heading ? <>In <strong>{plainHeading(f.heading)}</strong></> : "Before the first heading"}
      {f.line ? ` · line ${f.line}` : ""}</div>
    {f.paragraph ? <p className="lint-para">{hit ? <>{hit[0]}<mark>{hit[1]}</mark>{hit[2]}</> : f.paragraph}</p>
      : <p className="lint-quote">«{f.quote}»</p>}
    {f.paragraph && !hit && f.quote && <p className="lint-quote">«{f.quote}»</p>}
  </div>;
}

export function Lint({ transport, manuscript, tabs, ticked, setTicked, filter, onFilter, scope, onRun }: {
  transport: Transport; manuscript: string; tabs: TabInfo[]; ticked: string[]; setTicked: (v: string[]) => void;
  filter: string; onFilter: (f: string) => void;
  // One essay only (a workflow's lint step): no tab picker, its own keys.
  scope?: string;
  // Called after each run the author starts, and each re-run after a fix
  // or an ignore (not the re-run a reload makes): the workflow records it.
  onRun?: () => void;
}) {
  const store = scope ? `authorlm.wf.lint.${manuscript}.${scope}` : `authorlm.runs.${manuscript}.lint`;
  const [rules, setRules] = useState<string[]>(() => readJSON(`${store}.rules`, scope ? [...PROOF, ...STYLE] : PROOF));
  const [result, setResult] = useState<RunResult | null>(null);
  // What is running, per card or button (key → true): one card's Apply
  // never disables another's. "run" is the Run lint button alone.
  const [pending, setPending] = useState<Record<string, boolean>>({});
  const [cards, setCards] = useState<Record<string, Applied>>({});
  const [gone, setGone] = useState<string[]>([]);
  // The same list, for the check after a ruling (it runs before a render).
  const goneRef = useRef<string[]>([]);
  const hide = (ids: string[]) => { goneRef.current = [...new Set([...goneRef.current, ...ids])]; setGone(goneRef.current); };
  const unhide = (ids: string[]) => { goneRef.current = goneRef.current.filter(i => !ids.includes(i)); setGone(goneRef.current); };
  const [sync, setSync] = useState<SyncStatus>({ tabs: {}, busy: false });
  const [error, setError] = useState("");
  // Why the last one-by-one Apply did not land, shown under that finding's
  // own buttons: the page-level error sits at the top of the view, out of
  // sight on a phone, and an Apply that failed looked like a dead button
  // (owner, 2026-11-28: "I'm not able to apply this form").
  const lastError = useRef("");
  const [oneWhy, setOneWhy] = useState<{ id: string; text: string } | null>(null);
  const [pos, setPos] = useState<string>(() => recall(`${store}.pos`));
  // The old browser queue (before 2026-11-28 a one-by-one Apply only
  // queued its fix here): offered once, then cleared.
  const [legacy, setLegacy] = useState<Fix[]>(() => readJSON(`${store}.queued`, [] as Fix[]));
  const [preview, setPreview] = useState<{ key: string; label: string; fixes: Fix[]; out: Preview } | null>(null);
  const [draft, setDraft] = useState("");
  // Edit… on a spelling finding: the whole paragraph in a box, so a fix
  // that is not one word ("watchedthe" → "watched the") is the author's own
  // (owner, 2026-12-11: "You don't give me an edit button, so there's no way
  // for me to edit what has been proposed"). Closed for each new finding.
  const [editing, setEditing] = useState(false);
  const [typed, setTyped] = useState("");
  const [log, setLog] = useState<Batch[]>([]);
  const shownLog = scope ? log.filter(b => b.changes.some(c => c.file === scope)) : log;
  const [askedRule, askedFile] = filter.split(":");

  useEffect(() => { remember(`${store}.rules`, JSON.stringify(rules)); }, [store, rules]);
  useEffect(() => { remember(`${store}.pos`, pos); }, [store, pos]);
  useEffect(() => { remember(`${store}.queued`, legacy.length ? JSON.stringify(legacy) : ""); }, [store, legacy]);

  const loadLog = useCallback(async () => {
    try { const out = await transport.request<{ batches: Batch[] }>("lint.log", {}); setLog(out.batches || []); } catch { /* shown on use */ }
  }, [transport]);

  const loadStatus = useCallback(async () => {
    try { setSync(await transport.request<SyncStatus>("lint.status", {})); } catch { /* the next read */ }
  }, [transport]);

  // quiet: the re-run after an Apply, which shows no "Linting…" and keeps
  // the fixes just applied out of the list.
  const run = useCallback(async (files: string[], chosen: string[], quiet = false, reload = false): Promise<RunResult | null> => {
    if (!files.length) return null;
    if (!quiet) { setPending(p => ({ ...p, run: true })); setError(""); }
    try {
      const out = await transport.request<RunResult>("lint.run", { files, rules: chosen });
      if (out.error) { setError(out.error); return null; }
      setResult(out);
      if (!quiet) { setGone([]); goneRef.current = []; }
      remember(`${store}.last`, JSON.stringify({ files, rules: chosen }));
      if (!reload) onRun?.();
      return out;
    } catch (err) { setError((err as Error).message); return null; } finally { if (!quiet) setPending(p => ({ ...p, run: false })); }
  }, [transport, store, onRun]);

  // A reload runs the last lint again (it is free and quick), so the list and
  // the place in it come back.
  useEffect(() => {
    const last = readJSON<{ files: string[]; rules: string[] } | null>(`${store}.last`, null);
    if (last && last.files.length) void run(scope ? [scope] : last.files, last.rules, false, true);
    void loadLog();
    void loadStatus();
    // Once per page (and per essay): not again when `run` changes.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [store]);

  // While a tab is on its way to the Doc its state is read every second;
  // when the last one lands, the log is read again (its rows' Doc state).
  useEffect(() => {
    if (!sync.busy) return;
    const timer = window.setInterval(() => void loadStatus(), 1000);
    return () => { window.clearInterval(timer); void loadLog(); };
  }, [sync.busy, loadStatus, loadLog]);

  // A fix applied since the last run leaves the list at once; one the
  // server withdrew comes back.
  const withdrawn = new Set(Object.values(sync.tabs).flatMap(t => Object.entries(t.fixes || {})
    .filter(([, f]) => f.state === "withdrawn").map(([i]) => i)));
  const hidden = new Set(gone.filter(i => !withdrawn.has(i)));
  const isGone = (f: Finding) => hidden.has(f.id) || hidden.has(`${f.rule}:${f.file}`);
  const groups = (result?.groups || []).map(g => g.act === "count" ? g : { ...g, findings: g.findings.filter(f => !isGone(f)) })
    .map(g => g.act === "count" ? g : { ...g, count: g.findings.length }).filter(g => g.act === "count" || g.count > 0);
  // A rule or tab in the link that this run has no findings for (all fixed,
  // or not linted) narrows nothing, so the page never shows an empty list.
  const filterRule = groups.some(g => g.rule === askedRule) ? askedRule : "";
  const filterFile = result?.files.includes(askedFile) ? askedFile : "";
  const narrowed = (f: Finding) => (!filterRule || filterRule === "all" || f.rule === filterRule) && (!filterFile || f.file === filterFile);
  const oneByOne = useMemo(() => groups.filter(g => g.act === "one").flatMap(g => g.findings).filter(narrowed),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [groups, filterRule, filterFile]);
  const at = Math.max(0, oneByOne.findIndex(f => f.id === pos));
  const current = oneByOne[at];
  const busyOne = !!current && !!pending[`one:${current.id}`];
  useEffect(() => { setDraft(current?.paragraph || ""); setTyped(""); setEditing(false); }, [current?.id, current?.paragraph]);

  // A reload lands on the finding it left (its id is remembered).
  const [landed, setLanded] = useState(false);
  useEffect(() => {
    if (landed || !result || !pos) return;
    setLanded(true);
    window.requestAnimationFrame(() => document.querySelector(".lint-one")?.scrollIntoView({ block: "start" }));
  }, [result, pos, landed]);

  const step = (d: number) => { const next = oneByOne[Math.min(oneByOne.length - 1, Math.max(0, at + d))]; if (next) setPos(next.id); };
  // The finding a ruling moves to: the next, or the one before at the end.
  const moveOn = () => { const next = oneByOne[at + 1] || oneByOne[at - 1]; if (next) setPos(next.id); };

  // One request for one card or button (`key`): only it shows it running.
  const ask = async (key: string, method: string, params: Record<string, unknown>) => {
    setPending(p => ({ ...p, [key]: true })); setError(""); lastError.current = "";
    try {
      const out = await transport.request<Record<string, unknown> & { error?: string }>(method, params);
      if (out.error) { lastError.current = String(out.error); setError(lastError.current); return null; }
      return out;
    } catch (err) { lastError.current = (err as Error).message; setError(lastError.current); return null; } finally { setPending(p => ({ ...p, [key]: false })); }
  };
  // The quiet re-run after every apply or ruling: each finding's paragraph
  // comes from the file as it is now, so an edit box never starts from the
  // text before a fix.
  const relint = () => result ? run(result.files, rules, true) : Promise.resolve(null);
  const push = async (file: string) => {
    if (await ask(`push:${file}`, "lint.push", { file })) void loadStatus();
  };
  // After a ruling: a tab waiting for the Doc whose last one-by-one finding
  // is now ruled is pushed, once.
  const pushIfDone = async (fresh: RunResult | null) => {
    if (!fresh) return;
    let st: SyncStatus;
    try { st = await transport.request<SyncStatus>("lint.status", {}); } catch { return; }
    setSync(st);
    const left = new Set(fresh.groups.filter(g => g.act === "one").flatMap(g => g.findings)
      .filter(f => !goneRef.current.includes(f.id)).map(f => f.file));
    for (const [file, t] of Object.entries(st.tabs))
      if (t.state === "pending" && fresh.files.includes(file) && !left.has(file)) await push(file);
  };
  const showPreview = async (key: string, label: string, fixes: Fix[]) => {
    const out = await ask(`${key}:preview`, "lint.preview", { fixes }) as Preview | null;
    if (out) setPreview({ key, label, fixes, out });
  };
  // The file is written when lint.apply returns; the Doc follows, read
  // from lint.status.
  const settled = (key: string, out: Applied) => {
    setCards(c => ({ ...c, [key]: out }));
    hide(out.tabs.flatMap(t => [...t.applied, ...(t.accepted || [])]));
    void loadLog(); void loadStatus();
    return relint();
  };
  // Bulk: after its preview and confirm; its tab goes to the Doc at once.
  const apply = async (key: string, fixes: Fix[]) => {
    const out = await ask(key, "lint.apply", { fixes }) as Applied | null;
    if (!out) return;
    setPreview(p => p && p.key === key ? null : p);
    void settled(key, out);
  };
  // One by one: into the file now; the Doc when the tab's last finding is
  // ruled. Every applied fix keeps its own card with Undo.
  const [applied, setApplied] = useState<string[]>([]);
  const applyOne = async (fixes: Fix[], key = `one:${fixes[0].id}`) => {
    const id = fixes[0].id ?? "";
    setOneWhy(null);
    const out = await ask(key, "lint.apply", { fixes, hold: true }) as Applied | null;
    if (!out) {
      setOneWhy({ id, text: `Not applied: ${lastError.current || "the server did not answer; try again"}` });
      return null;
    }
    const blocked = out.tabs.flatMap(t => t.blocked.map(b => b.reason));
    if (out.applied === 0 && blocked.length) setOneWhy({ id, text: `Not applied: ${blocked.join("; ")}` });
    if (out.applied > 0) { moveOn(); setApplied(a => [key, ...a.filter(k => k !== key)]); }
    void pushIfDone(await settled(key, out));
    return out;
  };
  const acceptWord = async (f: Finding) => {
    if (await ask(`accept:${f.word}`, "lint.accept", { words: [f.word] })) { moveOn(); void pushIfDone(await relint()); }
  };
  const legitimate = async (f: Finding) => {
    if (await ask(`ignore:${f.id}`, "lint.ignore", { id: f.id, rule: f.rule, file: f.file, quote: f.quote })) { moveOn(); void pushIfDone(await relint()); }
  };
  // Undo puts the paragraphs back (the lint_changes log); a fix still
  // waiting for the Doc waits with it, and its finding comes back.
  const undo = async (batch: string, from?: string) => {
    const out = await ask(`undo:${batch}`, "lint.undo", { ids: [batch] }) as Applied | null;
    if (!out) return;
    const was = from ? cards[from] : undefined;
    if (was) unhide(was.tabs.flatMap(t => t.applied));
    void settled(`undo:${batch}`, out);
  };
  // The old queue: applied in one batch (two edits of one paragraph go in
  // order there), or dropped; either way it is cleared.
  const applyLegacy = async () => {
    const out = await applyOne(legacy, "legacy");
    if (!out) return;
    setLegacy([]);
    // Shown even when nothing landed: what did not, and why.
    setApplied(a => ["legacy", ...a.filter(k => k !== "legacy")]);
  };
  const again = async (file: string) => {
    if (await ask(`again:${file}`, "lint.retry", { file })) { void loadStatus(); void loadLog(); }
  };
  const againButton = (file: string, kind?: "push" | "retry") => kind &&
    <button className="pill" disabled={!!pending[`again:${file}`]} onClick={() => void again(file)}>
      {pending[`again:${file}`] ? "Sending…" : kind === "push" ? "Push again" : "Try again"}</button>;

  // One Apply's outcome on its own card: per tab, in the file or not,
  // where it stands with the Doc, and Undo / Push again / Try again.
  const outcome = (cardKey: string) => {
    const out = cards[cardKey];
    if (!out) return null;
    return <div className="lint-outcome">{out.tabs.map(t => {
      const ids = [...t.applied, ...(t.accepted || [])];
      const tab = sync.tabs[t.file];
      const states = ids.map(i => tab?.fixes?.[i]).filter(Boolean) as FixState[];
      // Until the server reports on these fixes, the click's own answer.
      const fix = states.find(f => f.state === "withdrawn" || f.state === "held") || states[0]
        || (t.doc ? { state: t.doc === "none" ? "in-file" : t.doc, reason: "" } : undefined);
      const undone = !!cards[`undo:${out.batch}`]?.tabs.some(u => u.applied.length > 0);
      const where = ids.length ? docWords(tab, fix) : { text: "", bad: false };
      const putBack = fix?.state === "withdrawn";
      return <div key={t.file} className="lint-tab-out">
        <span className="runs-name">{short(t.file)}</span>{" "}
        {t.applied.length > 0 && !putBack && <span className="state done">{cardKey.startsWith("undo:") ? "undone in the file" : undone ? "applied, then undone" : "applied in the file"}</span>}
        {t.applied.length === 0 && ids.length > 0 && !putBack && <span className="state">accepted</span>}
        {where.text && <span className={where.bad ? "moved bad-note" : "muted"}> · {where.text}</span>}
        {t.blocked.map(b => <div key={b.id} className="moved bad-note">Not applied: {b.reason}
          {b.choice && <div className="lint-choice">
            <p className="muted">In the file now:</p><p className="lint-para">{b.choice.kept}</p>
            <p className="muted">The other edit:</p><p className="lint-para">{b.choice.other}</p>
            <div className="devedit-actions"><button className="btn take" disabled={!!pending[`one:${b.id}:choice`]}
              onClick={() => void applyOne([{ ...b.choice!.fix, id: `${b.id}:choice` }])}>Use the other edit</button></div>
          </div>}</div>)}
        {t.warnings.map((w, i) => <div key={i} className="moved">{w}</div>)}
        <span className="devedit-actions">
          {againButton(t.file, where.again)}
          {t.applied.length > 0 && !putBack && !undone && !cardKey.startsWith("undo:") &&
            <button className="pill" disabled={!!pending[`undo:${out.batch}`]} onClick={() => void undo(out.batch, cardKey)}>
              {pending[`undo:${out.batch}`] ? "Undoing…" : "Undo"}</button>}
        </span>
      </div>;
    })}</div>;
  };
  // Tabs not settled with the Doc, for the line at the top.
  const unsettled = Object.entries(sync.tabs).filter(([, t]) => ["queued", "syncing", "held", "withdrawn"].includes(t.state));
  // Tabs whose file is ahead of the Doc by one-by-one fixes, waiting for
  // the last ruling: never invisible.
  const ahead = Object.entries(sync.tabs).filter(([, t]) => t.state === "pending" && (t.ahead || 0) > 0);

  // The fix a finding's main button makes (the "a" key).
  const primary = (f: Finding | undefined): Fix | null => {
    if (!f) return null;
    if (f.rule === "spelling" && editing && f.paragraph && draft.trim() && draft !== f.paragraph)
      return { id: f.id, kind: "paragraph", file: f.file, rule: f.rule, old: f.paragraph, new: draft, line: f.line };
    if (f.rule === "spelling") {
      const to = typed.trim() || f.suggestions?.[0];
      return to ? { id: f.id, kind: "word", file: f.file, rule: f.rule, word: f.word, to } : null;
    }
    if (f.rule === "doubled-word" && draft === f.paragraph && f.suggested)
      return { id: f.id, kind: "paragraph", file: f.file, rule: f.rule, old: f.paragraph, new: f.suggested, line: f.line };
    if (f.paragraph && draft.trim() && draft !== f.paragraph)
      return { id: f.id, kind: "paragraph", file: f.file, rule: f.rule, old: f.paragraph, new: draft, line: f.line };
    return null;
  };

  // Keyboard: j / ArrowDown next, k / ArrowUp previous, a apply, s skip.
  // Never while a text box has focus.
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      const t = e.target as HTMLElement | null;
      if (t && (t.tagName === "TEXTAREA" || t.tagName === "INPUT" || t.isContentEditable)) return;
      if (e.metaKey || e.ctrlKey || e.altKey) return;
      if (e.key === "j" || e.key === "ArrowDown") { e.preventDefault(); step(1); }
      else if (e.key === "k" || e.key === "ArrowUp") { e.preventDefault(); step(-1); }
      else if (e.key === "s") { e.preventDefault(); step(1); }
      else if (e.key === "a") { const fix = primary(current); if (fix && !pending[`one:${fix.id}`]) { e.preventDefault(); void applyOne([fix]); } }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  });

  const ticks = (list: string[], set: (v: string[]) => void, key: string) => set(list.includes(key) ? list.filter(k => k !== key) : [...list, key]);
  const rulePicker = (title: string, names: string[]) => (
    <div className="lint-rules">
      <span className="runs-group-title">{title}</span>
      <button className="pill" onClick={() => setRules([...new Set([...rules, ...names])])}>All</button>
      <button className="pill" onClick={() => setRules(rules.filter(r => !names.includes(r)))}>None</button>
      <div className="lint-chips">{names.map(r => (
        <label key={r} className={`pill${rules.includes(r) ? " on" : ""}`}>
          <input type="checkbox" className="lint-hide" checked={rules.includes(r)} onChange={() => ticks(rules, setRules, r)} />{ruleName(r)}
        </label>))}</div>
    </div>
  );

  // A bulk card stays while it has an outcome to show, even when its last
  // finding is fixed.
  const bulkGroups = (result?.groups || []).filter(g => g.act === "bulk").map(g => groups.find(x => x.rule === g.rule) || { ...g, findings: [], count: 0 });
  const countGroups = groups.filter(g => g.act === "count");
  const lawLine = (files: string[]) => {
    const laws = [...new Set(files.map(f => result?.quote_laws[f]?.statement).filter(Boolean))];
    return laws.length ? <p className="muted">The style law on quote marks: {laws.map(l => `“${l}”`).join("; ")}</p>
      : <p className="muted">No style law states the quote marks for these tabs, so each tab is moved to the style it uses more.</p>;
  };

  return (
    <div className="lint">
      {error && <div className="status bad">{error}</div>}
      <section className="card">
        <div className="card-head"><span>Lint</span><span className="badge">{scope ? short(scope) : `${ticked.length} tab${ticked.length === 1 ? "" : "s"}`}</span>
          <span className="badge">{rules.length} rules</span></div>
        {!scope && <p className="muted">Lint is deterministic and free: it runs on the server at once, calls no model and writes nothing. Fixes you apply go into the file at once; no form is made. A bulk fix goes to its Doc tab in the background; one-by-one fixes go to the tab together, once its last finding is ruled.</p>}
        {ahead.length > 0 && <div className="lint-sync lint-ahead">{ahead.map(([file, t]) =>
          <div key={file} className="lint-tab-out"><span className="runs-name">{short(file)}</span>
            <span className="muted"> · The file is {t.ahead} fix{t.ahead === 1 ? "" : "es"} ahead of its Doc tab.</span>{" "}
            <button className="pill" disabled={!!pending[`push:${file}`]} onClick={() => void push(file)}>{pending[`push:${file}`] ? "Pushing…" : "Push to the Doc now"}</button></div>)}</div>}
        {unsettled.length > 0 && <div className="lint-sync">{unsettled.map(([file, t]) => {
          const w = docWords(t);
          return <div key={file} className="lint-tab-out"><span className="runs-name">{short(file)}</span>
            <span className={w.bad ? "moved bad-note" : "muted"}> · {w.text}{t.waiting > 0 && !w.bad ? ` (${t.waiting} fix${t.waiting === 1 ? "" : "es"})` : ""}</span>
            {" "}{againButton(file, w.again)}</div>;
        })}</div>}
        {!scope && <><div className="devedit-actions">
          <button className="pill" onClick={() => setTicked(tabs.map(t => t.file))}>All tabs</button>
          <button className="pill" onClick={() => setTicked([])}>None</button>
        </div>
        <div className="runs-tabs lint-tabs">{tabs.map(t => (
          <label key={t.file} className="runs-tab">
            <input type="checkbox" checked={ticked.includes(t.file)} onChange={() => ticks(ticked, setTicked, t.file)} />
            <span className="runs-tab-body"><span className="runs-name">{t.title}</span><span className="muted"> {t.file}{t.checked_out ? " · in the Doc (pulled first, pushed after)" : ""}</span>
              {t.owner_edits && <span className="moved bad-note">Not linted, no fix applied: {t.owner_edits}</span>}</span>
          </label>))}</div></>}
        {/* Inside a workflow (scope) the rules are a setting seldom
            touched: they fold under Run lint, so the button is in sight. */}
        {!scope && <>{rulePicker("Proof rules", PROOF)}
        {rulePicker("Style checks", STYLE)}</>}
        <div className="devedit-actions">
          <button className="btn take" disabled={!!pending.run || !ticked.length || !rules.length} onClick={() => void run(ticked, rules)}>
            {pending.run ? "Linting…" : scope ? (result ? "Run lint again" : "Run lint") : `Run lint on ${ticked.length} tab${ticked.length === 1 ? "" : "s"}`}</button>
        </div>
        {scope && <details><summary className="muted">Rules: {rules.length} ticked</summary>
          {rulePicker("Proof rules", PROOF)}
          {rulePicker("Style checks", STYLE)}</details>}
      </section>

      {result && <section className="card">
        <div className="card-head"><span>Findings by rule</span><span className="badge">{result.files.length} tabs linted</span></div>
        <div className="lint-chips">
          <button className={`pill${!filterRule || filterRule === "all" ? " on" : ""}`} onClick={() => onFilter(filterFile ? `all:${filterFile}` : "")}>All</button>
          {groups.map(g => <button key={g.rule} className={`pill${filterRule === g.rule ? " on" : ""}`}
            onClick={() => onFilter(filterRule === g.rule ? "" : `${g.rule}${filterFile ? `:${filterFile}` : ""}`)}>
            {ruleName(g.rule)} · {g.count}{g.act === "bulk" ? " (bulk)" : ""}</button>)}
        </div>
        {!scope && <div className="lint-chips">
          <span className="muted">Tab:</span>
          <button className={`pill${!filterFile ? " on" : ""}`} onClick={() => onFilter(filterRule && filterRule !== "all" ? filterRule : "")}>Every linted tab</button>
          {result.files.map(f => <button key={f} className={`pill${filterFile === f ? " on" : ""}`} onClick={() => onFilter(`${filterRule || "all"}:${f}`)}>{short(f)}</button>)}
        </div>}
        {groups.length === 0 && <p className="muted">Nothing found.</p>}
        {Object.entries(result.held ?? {}).map(([file, why]) => <p key={file} className="moved bad-note">{short(file)} not linted: {why}</p>)}
        {Object.keys(result.ignored).length > 0 && <p className="muted">Left out as legitimate uses: {Object.entries(result.ignored).map(([r, n]) => `${n} ${ruleName(r)}`).join(", ")} (listed in {result.ignore_file}; delete a line there to see one again).</p>}
      </section>}

      {result && oneByOne.length > 0 && <section className="card lint-one">
        <div className="card-head"><span>One by one</span><span className="badge">{at + 1} of {oneByOne.length}</span></div>
        <p className="muted">Keys: j or ↓ next, k or ↑ previous, a apply, s skip. Each Apply writes the file at once; the Doc tab gets them in one push when the tab's last finding is ruled.</p>
        {current && <div className="lint-finding">
          <div className="forms-file-head"><span className="state">{ruleName(current.rule)}</span>
            <span className="runs-name">{short(current.file)}{current.line ? `:${current.line}` : ""}</span>
</div>
          <p>{current.message}</p>
          <Where f={current} />
          {current.rule === "spelling" ? <>
            <div className="devedit-actions">
              {(current.suggestions || []).map(s => <button key={s} className="btn take" disabled={busyOne} onClick={() => void applyOne([{ id: current.id, kind: "word", file: current.file, rule: "spelling", word: current.word, to: s }])}>
                {current.word} → {s}{current.uses && current.uses > 1 ? ` (${current.uses} uses)` : ""}</button>)}
            </div>
            <div className="devedit-actions">
              <input className="runs-find lint-typed" value={typed} placeholder="Type a correction" aria-label="Type a correction" onChange={e => setTyped(e.target.value)} />
              <button className="btn" disabled={!typed.trim() || busyOne} onClick={() => void applyOne([{ id: current.id, kind: "word", file: current.file, rule: "spelling", word: current.word, to: typed.trim() }])}>{busyOne ? "Applying…" : "Apply"}</button>
            </div>
            <div className="devedit-actions">
              <button className="btn" disabled={!!pending[`accept:${current.word}`]} onClick={() => void acceptWord(current)} title={`Adds it to ${result?.accepted_file}`}>Accept “{current.word}” for the book</button>
              {current.paragraph != null && !editing && <button className="btn" onClick={() => setEditing(true)}>Edit…</button>}
              <button className="btn plain" onClick={() => step(1)}>Skip</button>
            </div>
            {editing && current.paragraph != null && <>
              <p className="muted">Change the paragraph as you want it, then Apply.</p>
              <textarea className="md-raw lint-text" value={draft} spellCheck={false} autoFocus
                aria-label="The paragraph, to edit" onChange={e => setDraft(e.target.value)} />
              <div className="devedit-actions">
                <button className="btn take" disabled={!draft.trim() || draft === current.paragraph || busyOne}
                  onClick={() => void applyOne([{ id: current.id, kind: "paragraph", file: current.file, rule: current.rule, old: current.paragraph, new: draft, line: current.line }])}>{busyOne ? "Applying…" : "Apply"}</button>
                <button className="btn plain" onClick={() => { setEditing(false); setDraft(current.paragraph || ""); }}>Cancel</button>
              </div>
            </>}
          </> : <>
            {current.paragraph != null && <p className="muted">Lint proposes no wording here: edit the paragraph in the box, then Apply.</p>}
            {current.paragraph != null && <textarea className="md-raw lint-text" value={draft} spellCheck={false}
              aria-label="The paragraph, to edit" onChange={e => setDraft(e.target.value)} />}
            <div className="devedit-actions">
              {current.rule === "doubled-word" && current.suggested && <button className="btn take" disabled={busyOne} onClick={() => void applyOne([{ id: current.id, kind: "paragraph", file: current.file, rule: current.rule, old: current.paragraph, new: current.suggested, line: current.line }])}>Delete one</button>}
              {current.paragraph != null && <button className="btn take" disabled={!draft.trim() || draft === current.paragraph || busyOne}
                onClick={() => void applyOne([{ id: current.id, kind: "paragraph", file: current.file, rule: current.rule, old: current.paragraph, new: draft, line: current.line }])}>{busyOne ? "Applying…" : "Apply"}</button>}
              <button className="btn" disabled={!!pending[`ignore:${current.id}`]} onClick={() => void legitimate(current)}>{current.rule === "doubled-word" ? "Keep (meant)" : "Legitimate use"}</button>
              <button className="btn plain" onClick={() => step(1)}>Skip</button>
            </div>
          </>}
          {oneWhy && oneWhy.id === current.id && <div className="status bad" role="alert">{oneWhy.text}</div>}
          <div className="devedit-actions">
            <button className="pill" disabled={at === 0} onClick={() => step(-1)}>Previous</button>
            <button className="pill" disabled={at >= oneByOne.length - 1} onClick={() => step(1)}>Next</button>
          </div>
        </div>}
      </section>}

      {legacy.length > 0 && <div className="bar confirm runs-confirm lint-legacy">
        <span><strong>{legacy.length} fix{legacy.length === 1 ? "" : "es"} you accepted earlier {legacy.length === 1 ? "was" : "were"} never applied</strong>: {legacy.map(q => `${short(q.file)} ${q.kind === "word" ? `${q.word} → ${q.to}` : ruleName(q.rule)}`).join("; ")}.</span>
        <button className="btn take" disabled={!!pending.legacy} onClick={() => void applyLegacy()}>{pending.legacy ? "Applying…" : "Apply them now"}</button>
        <button className="btn plain" disabled={!!pending.legacy} onClick={() => setLegacy([])}>Drop them</button>
      </div>}
      {applied.length > 0 && <section className="card"><div className="card-head"><span>Applied one by one</span>
        <span className="badge">{applied.length}</span>
        <button className="pill runs-close" onClick={() => setApplied([])}>Close</button></div>
        {applied.map(k => <div key={k}>{outcome(k)}</div>)}</section>}

      {result && bulkGroups.map(g => {
        const items = g.findings.filter(narrowed);
        const done = Object.keys(cards).filter(k => k.startsWith(`bulk:${g.rule}:`));
        if (!items.length && !done.length) return null;
        const files = [...new Set(items.map(f => f.file))];
        return <section key={g.rule} className="card">
          <div className="card-head"><span>{ruleName(g.rule)}</span><span className="badge">{items.length} finding{items.length === 1 ? "" : "s"}</span><span className="badge">bulk</span></div>
          {done.map(k => <div key={k}>{outcome(k)}</div>)}
          {g.rule === "quote-style" && lawLine(files)}
          {g.rule === "spelling-variant" ? <>
            <p className="muted">One word at a time: convert every use in the chosen tabs, or accept the spelling for the book.</p>
            {Object.entries(items.reduce((acc, f) => { (acc[f.word || ""] = acc[f.word || ""] || []).push(f); return acc; }, {} as Record<string, Finding[]>)).map(([word, fs]) => {
              const uses = fs.reduce((n, f) => n + (f.uses || 0), 0);
              const to = fs[0].to;
              const fixes: Fix[] = fs.map(f => ({ id: `${f.id}`, kind: "word", file: f.file, rule: "spelling-variant", word, to: to || "" }));
              return <div key={word} className="lint-word">
                <span className="runs-name">{word}</span><span className="muted"> {uses} use{uses === 1 ? "" : "s"} in {fs.map(f => short(f.file)).join(", ")}</span>
                <div className="devedit-actions">
                  {to && <button className="btn take" disabled={!!pending[`bulk:${g.rule}:${word}:preview`] || !!pending[`bulk:${g.rule}:${word}`]} onClick={() => void showPreview(`bulk:${g.rule}:${word}`, `Convert all ${uses} “${word}” → “${to}”`, fixes)}>{pending[`bulk:${g.rule}:${word}`] ? "Applying…" : `Convert all ${uses} “${word}” → “${to}”`}</button>}
                  <button className="btn" disabled={!!pending[`accept:${word}`]} onClick={() => void acceptWord(fs[0])}>Accept “{word}” for the book</button>
                </div>
              </div>;
            })}
          </> : <>
            <p className="muted">{g.rule === "quote-style" ? "Every quote mark and apostrophe of the other style is changed; code, links and tags are left alone." : g.rule === "dash-form" ? "Each hyphen or double hyphen typed for a dash, spaced en dash, and em dash of the other form becomes the house em dash (closed unless a style law says spaced); hyphens in words and ranges are left alone." : "Tracking tags (utm_ and the like) are taken out of each link; the rest of the link is kept."}</p>
            <div className="devedit-actions">
              {files.map(f => { const k = `bulk:${g.rule}:${f}`; return <button key={f} className="pill" disabled={!!pending[k] || !!pending[`${k}:preview`]} onClick={() => void showPreview(k, `${ruleName(g.rule)} on ${short(f)}`, [{ id: `${g.rule}:${f}`, kind: bulkKind(g.rule), file: f, rule: g.rule }])}>{pending[k] ? "Applying…" : `Apply on ${short(f)}`}</button>; })}
              {files.length > 1 && <button className="btn take" disabled={!!pending[`bulk:${g.rule}:all`] || !!pending[`bulk:${g.rule}:all:preview`]} onClick={() => void showPreview(`bulk:${g.rule}:all`, `${ruleName(g.rule)} on ${files.length} tabs`, files.map(f => ({ id: `${g.rule}:${f}`, kind: bulkKind(g.rule), file: f, rule: g.rule })))}>{pending[`bulk:${g.rule}:all`] ? "Applying…" : `Apply on all ${files.length} tabs`}</button>}
            </div>
          </>}
          {preview && preview.key.startsWith(`bulk:${g.rule}:`) && <div className="lint-preview">
            <p><strong>{preview.label}: {preview.out.count} change{preview.out.count === 1 ? "" : "s"}</strong> ({Object.entries(preview.out.files).map(([f, n]) => `${short(f)} ${n}`).join(", ")}). The first {preview.out.pairs.length} paragraphs:</p>
            {preview.out.pairs.map((p, i) => <div key={i} className="lint-pair"><span className="muted">{short(p.file)}:{p.line}{p.heading ? ` · ${plainHeading(p.heading)}` : ""}</span><Diff segments={p.segments} /></div>)}
            <div className="devedit-actions"><button className="btn take" disabled={!!pending[preview.key] || !preview.out.count} onClick={() => void apply(preview.key, preview.fixes)}>{pending[preview.key] ? "Applying…" : `Apply ${preview.out.count}`}</button>
            <button className="btn plain" onClick={() => setPreview(null)}>Not now</button></div>
          </div>}
        </section>;
      })}

      {result && countGroups.map(g => <section key={g.rule} className="card">
        <details><summary className="card-head"><span>{ruleName(g.rule)}</span><span className="badge">{g.count}</span><span className="badge">for a chat session</span></summary>
          <p className="muted">{g.note}</p></details>
      </section>)}

      {/* Inside a workflow (scope), only this essay's fixes, and no card
          until there is one: another essay's history is not this work. */}
      {(!scope || shownLog.length > 0) && <section className="card">
        <div className="card-head"><span>Changes made here</span><span className="badge">{shownLog.length} apply click{shownLog.length === 1 ? "" : "s"}</span></div>
        <p className="muted">Every paragraph a fix changed, before and after, is kept in the workspace database (table lint_changes), with where it stands with the Doc. Undo puts the before back in the file at once; the tab follows the same way.</p>
        {shownLog.length === 0 && <p className="muted">Nothing applied from this page yet.</p>}
        {shownLog.slice(0, 20).map(b => {
          const open = b.changes.filter(c => !c.undone_at);
          return <details key={b.batch} className="lint-batch">
            <summary><span className="runs-name">{new Date(b.at).toLocaleString()}</span> <span className="muted">{b.changes.length} paragraph(s) in {[...new Set(b.changes.map(c => short(c.file)))].join(", ")} · {[...new Set(b.changes.map(c => c.rule))].join(", ")}{open.length ? "" : " · undone"}</span></summary>
            {b.changes.map(c => <div key={c.id} className="lint-pair"><span className="muted">{short(c.file)}:{c.line}{rowWords(c)}{c.undone_at ? " · undone" : ""}</span>
              <Diff segments={c.segments} /></div>)}
            {open.some(c => c.doc !== "withdrawn") && <button className="btn" disabled={!!pending[`undo:${b.batch}`]} onClick={() => void undo(b.batch)}>{pending[`undo:${b.batch}`] ? "Undoing…" : "Undo this apply"}</button>}
            {outcome(`undo:${b.batch}`)}
          </details>;
        })}
      </section>}
    </div>
  );
}
