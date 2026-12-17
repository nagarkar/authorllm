import { useCallback, useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from "react";
import type { ReactNode } from "react";
import { useAudioEpoch } from "./audioGain";
import type { Transport } from "./transport";
import { recall, remember } from "./remember";
import { diffWords } from "./wordDiff";
import { EDIT_RULE, applyEdit, backspace, deleteRange, forwardDelete, hasReserved, insertAt, renderHtml, savedText, toMarked } from "./formMarks";
import type { Edited } from "./formMarks";
import { Lint } from "./Lint";
import { markdownToHtml } from "./markdown";
import { ping, pingMode, setPingMode, testPing } from "./ping";
import type { PingMode } from "./ping";

// Mirrors workflow_page.dispatch (authorlm/workflow_page.py): the per-essay
// editing workflow (docs/plans/filter-lens-consolidation.md §11.9). Each
// essay's workflows and their instances; the open instance's current step:
// the three lists with recommendations (Q1, Q3), the letter to rule (Q4,
// Q21d, Q21e), the unit form with its four actions (Q8a, Q8b, Q11), the
// beat plan (Q18), the wrap-up (Q23, Q24), the filter checklist (Q12),
// skips, engine and unit switches with a reason (Q6-Q9), and usage (Q7).
// Every write goes through the workflow package; the page never writes the
// essay file: a change lands only as a form the author accepts.
//
// Where each choice lives (owner's rule in ~/.claude/CLAUDE.md, "Web page
// state survives a reload", 2026-11-21):
// - the essay, the instance and the step being looked at → the URL hash
//   (#<ms>/workflows:<essay>/<instance>/<step>), since they name what is on
//   screen and are worth bookmarking (App.tsx writes the hash from `route`);
// - the listen voice → localStorage `authorlm.workflowVoice` (a personal
//   setting; its own key, because "browser voice" is offered only here and
//   the other pages' Listen buttons cannot play it);
// - the scroll position → localStorage per manuscript and instance
//   (`authorlm.wf.scroll.<ms>.<instance>`), a place in a long page, restored
//   after the instance loads;
// - an unsaved draft of the brief → localStorage per manuscript and
//   instance (`authorlm.wf.briefDraft.<ms>.<instance>`), half-written text
//   that is personal and not worth a link; a reload reopens the editor
//   with it, and Save or Cancel clears it;
// - an unsaved edit of the letter's Keep list or of one finding →
//   localStorage per manuscript and instance (`authorlm.wf.keepDraft.<ms>.
//   <instance>`, `authorlm.wf.findingDraft.<ms>.<instance>.<item>`), as
//   JSON: half-made edits, personal, not worth a link; a reload reopens the
//   editor with them, and Save or Cancel clears them;
// - an unsent note for "Revise the letter" → localStorage per manuscript
//   and instance (`authorlm.wf.reviseNote.<ms>.<instance>`), half-written
//   text like the brief's draft; sending or Cancel clears it;
// - the reason and brief of an unsent "Start over from here" →
//   localStorage per manuscript and instance (`authorlm.wf.restartDraft.
//   <ms>.<instance>`, JSON), cleared when the new instance starts;
// - an unsent message to the engine about the letter or about one unit →
//   localStorage per manuscript, instance and unit (`authorlm.wf.discuss.
//   <ms>.<instance>.<label>`, label "letter" for the letter): half-written
//   text; it is cleared only once the server has taken the message, which
//   then shows in the thread from the running turn until the reply lands;
// - an unsaved edit of a unit's form (in place, in the Doc's <<old>>{{new}}
//   notation) → localStorage per manuscript, instance and unit
//   (`authorlm.wf.formEdit.<ms>.<instance>.<label>`, JSON {seq, text}):
//   half-made text; a reload reopens the editor with it while the form is
//   the same one, and Save or Cancel clears it;
// - whether hidden blurbs are shown → localStorage per manuscript.
// - at the lint step, the rule the Lint view is narrowed to →
//   localStorage per manuscript and essay (`authorlm.wf.lintFilter.<ms>.
//   <file>`): a place inside the step, not what the link names (the hash
//   already names the essay, instance and step). The Lint view keeps its
//   own choices under `authorlm.wf.lint.<ms>.<file>` (Lint.tsx).

interface Usage { turns?: number; input?: number; cached?: number; output?: number; dollars?: number; est_subscription?: number; }
interface InstRow { id: string; kind: string; number: number; step: string; engine: string; model: string; created: string; finished: string | null; abandoned?: boolean; archived?: boolean; }
interface Essay { file: string; instances: InstRow[]; open: string | null; new?: boolean; }
interface Overview {
  manuscript: string; essays: Essay[]; kinds: string[]; steps: string[]; engines: string[]; planned_engines: string[];
  units: string[]; modes: string[]; usage: { month: Usage; month_name: string; total: Usage };
}
interface Instance {
  id: string; file: string; kind: string; number: number; step: string; brief: string;
  reference: string[]; voice: string[]; aware: string[]; edit: string[]; sources: string[]; engine: string; model: string;
  unit: string; construction_mode: string; filter_unit: string; filters: string[]; filters_confirmed: boolean;
  carried_from: string | null;
}
// A change of a form (workflow/edits.py): replace, insert, cut or move.
interface Change { kind: "replace" | "insert" | "cut" | "move"; original: string; where: string; quote: string; text: string; }
interface Placement { where: string; quote: string; supersedes: string[]; }
interface Form { seq: number; reason: string; proposed: string; text: string; engine: string; model: string; changes?: Change[]; placement?: Placement | null; mechanical?: boolean; unapplied?: string;
  elsewhere?: { before: string; after: string } | null;
  // A discussion's revised form keeps the one it replaced (`previous`); a
  // form put back by "Back to the previous proposal" names it (`restored`).
  previous?: { seq: number; reason: string; proposed: string } | null; restored?: number | null; }
// One exchange of a discussion: the author's words and the engine's reply.
interface Said { seq: number; author: string; reply: string; at: string; earlier?: boolean; revised?: boolean; }
interface Unit {
  label: string; kind: string; n?: number; beat?: number; before: string; state: string; text?: string; form?: Form; turns?: number; thread?: Said[];
  // Why the walk passed over it without the engine: "an illustration",
  // "a scene break", "a note inside [Omit]" (workflow_page.not_prose).
  skipped?: string;
  anchor?: { where: string; quote: string }; placement?: Placement | null; applied?: Change[]; parent?: string; children?: string[]; unapplied?: string; file?: string;
  // The filters: the unit's changes are one form, shown as the unit's word
  // diff (workflow_page._walk_over, merge).
  merged?: boolean;
}
interface Walk {
  mode: string; unit: string; asked_unit: string; units: Unit[]; next: string | null; end: boolean; fallback: boolean;
  beat?: number; beat_open?: boolean; paragraphs_before?: number; concluded?: boolean; unclaimed?: number[]; cover_asked?: boolean;
  earlier: { label: string; kind: string; state: string; text: string; stretch: number }[];
  reopen?: { label: string; finding: string; title: string; quote: string }[];
}
interface Estimate { engine: string; billed: boolean; model?: string; turns?: number; input_per_turn?: number; output_per_turn?: number; per_turn?: number | null; total?: number | null; why?: string; }
interface LintRun { at: string; counts: Record<string, number>; total: number; source?: "file" | "working"; ignored?: number; findings: { severity: string; code: string; message: string; quote: string; line?: number | null }[]; }
interface Finding {
  item: string; verdict: string | null; reason: string | null; n?: number; title: string; where: string; what: string; why: string; direction: string; tier: string; text: string;
  edited: string[]; original: Record<string, string>;
  continues?: { item: string; title: string; verdict: string | null; reason: string | null } | null;
}
interface EarlierLetter { revision: number; step: string; note: string; at: string; seq: number; findings: Finding[]; }
interface Letter {
  drafted: boolean; redraft: boolean; text: string; findings: Finding[]; keep: string[]; keep_letter: string[]; keep_edited: boolean;
  passes: Record<string, { needed: boolean; reason: string }>; notes: string[];
  discussion: { seq: number; action: string; author: string; reply: string; reason: string; at: string; earlier?: boolean }[];
  accepted_without_findings: boolean;
  revise: boolean; open: boolean; revision: number; earlier: EarlierLetter[]; revised_at: string; note: string; unruled: string[];
}
interface Rec { list: string; essay: string; change: string; reason: string; label: string; answer: string; }
interface Decision { id: string; kind: string; reason: string; words: string; detail: Record<string, any>; created_at: string; law_id?: string | null; }
// A principle or ruling with its style law once promoted (workflow/promote.py).
interface PromoLaw { id: string; aspect?: string; statement?: string; status?: string; guide?: string | null; file?: string | null; missing?: boolean; }
interface Promotions { decisions: (Decision & { law: PromoLaw | null })[]; aspects: string[]; guides: string[]; root: string | null; }
interface Blurb { text: string; last_used: string | null; hidden: number; }
interface View {
  instance: Instance; gate: string | null; next_step: string | null; decisions: Decision[];
  since_last: { added: string[]; removed: string[] }; order: string[]; drafts?: string[]; protected: boolean;
  // The essay changed since the workflow last saw it: the brief is updated
  // before the next model turn (workflow/attention.py).
  brief_check?: string | null;
  usage: { instance: Usage; essay: Usage; month: Usage; month_name: string; total: Usage };
  blurbs: Blurb[]; supported_tags: string[];
  letter: Letter; recommendations: { asked: boolean; items: Rec[]; text: string };
  walk?: Walk; wrapup?: { drafted: boolean; items: Unit[]; principles: { words: string; scope: string }[]; text: string };
  checklist?: { passes: { name: string; stage: string; ticked: boolean; why: string; summary?: string; letter?: { needed: boolean; reason: string } }[]; confirmed: boolean; audiobook: boolean; revised_here?: boolean };
  principles: Decision[]; skipped: Decision[]; promotions: Promotions;
  unplaced?: { label: string; kind: string; text: string }[]; lint?: LintRun | null;
  turns: { seq: number; step: string; unit_label: string; action: string; reason: string }[];
  landing: Landing; landed?: LandResult | null;
  job: Job | null; failed_attempts: Job[];
  // The next filter section, drafted ahead while this one is reviewed
  // (workflow_page.draft_ahead); never a job card, never a second form.
  ahead?: { label: string; after: string; state: "drafting" | "ready"; elapsed: number; id: string } | null;
  summaries?: { total: number; stale: string[]; missing: string[] };
  abandoned: { reason: string; at: string; step: string; successor: string | null } | null;
  restarted_from: { id: string; reason: string } | null;
  archived?: { reason: string; at: string; step: string } | null;
}
// A model turn running in the background (workflow/jobs.py), or the last
// one that failed; the page polls the instance while one runs.
interface Job {
  id: string; method: string; params: Record<string, unknown>; state: string; error: string;
  progress: { requests?: number; last?: string; done?: number; total?: number };
  started_at: string; finished_at: string | null; elapsed: number;
}
// `insert`: the ruling only adds text (its anchor), shown as added, never
// as a swap of its anchor paragraph (landing.ruled_units).
interface LandUnit { step: string; stretch: number; label: string; original: string; new: string; reason: string; status?: string;
  insert?: { where: string; quote: string } | null; }
interface Landing {
  landed: number; waiting: number; left?: number; needs_owner: LandUnit[]; file_changed: boolean;
  last: { created_at: string; trigger: string; landed: number; pushed: number; note: string } | null;
}
interface LandResult { dry_run: boolean; note: string; written: boolean; pushed: boolean; units: LandUnit[]; }

export interface WorkflowRoute { essay: string; instance: string; step: string; }
export const parseRoute = (item: string): WorkflowRoute => {
  const [essay = "", instance = "", step = ""] = (item || "").split("/");
  return { essay, instance, step };
};
export const routeItem = (r: WorkflowRoute) => [r.essay, r.instance, r.step].join("/").replace(/\/+$/, "");

const LISTS = ["reference", "voice", "aware", "edit", "sources"] as const;
const LIST_WORDS: Record<string, string> = {
  reference: "Reference — content binds; never imitated for style",
  voice: "Voice — style to match",
  aware: "Aware — summaries to keep in mind",
  edit: "Also edit — other essays this workflow may change",
  sources: "Sources — drafts outside the book (_drafts/) the engine reads whole",
};
const STEP_WORDS: Record<string, string> = {
  start: "Start", letter: "Letter", construction: "Construction", wrapup: "Wrap-up",
  filters: "Filters", lint: "Lint", done: "Done",
};
// The steps at which the letter in force is revised, ruled and edited
// (core.LETTER_STEPS, with the owner's words).
const LETTER_STEPS = ["letter", "construction", "wrapup", "filters"];
const STATE_WORDS: Record<string, string> = {
  open: "not yet worked", pending: "waiting for you", passed: "no change needed",
  accepted: "accepted", rejected: "kept the original", dropped: "dropped", edited: "your text",
  split: "several changes", gone: "taken out by an earlier change",
};
// How construction walks the essay: the construction mode × the unit, in
// plain words (owner, 2026-11-26, at the letter step: "I didn't see any
// option to change from the default to section by section in the UI.").
// The choice lives on the server (the instance's construction_mode and
// unit), so nothing of it goes into browser storage.
const WALKS: { mode: string; unit: string; label: string }[] = [
  { mode: "apply-findings", unit: "paragraph", label: "Apply the findings, paragraph by paragraph" },
  { mode: "apply-findings", unit: "section", label: "Apply the findings, section by section" },
  { mode: "beats", unit: "section", label: "Rebuild section by section: plan each section, then write it whole" },
  { mode: "beats", unit: "paragraph", label: "Rebuild section by section: plan each section, then write it paragraph by paragraph" },
];
const MODE_WORDS: Record<string, string> = {
  "apply-findings": "Apply the findings",
  beats: "Rebuild section by section: plan each section, then write it",
};
const UNIT_WORDS: Record<string, string> = { paragraph: "paragraph by paragraph", section: "section by section" };
const walkLabel = (mode: string, unit: string) =>
  WALKS.find(w => w.mode === mode && w.unit === unit)?.label || `${MODE_WORDS[mode] || mode}, ${UNIT_WORDS[unit] || unit}`;
// Before construction a choice needs no reason of the author's (the server
// asks for one once the instance has turns, so it gets this one);
// mid-construction the author gives one.
const BEFORE_CONSTRUCTION = "chosen before construction";

function WalkChoice({ inst, ov, run, busy }: {
  inst: Instance; ov: Overview; busy: boolean;
  run: (m: string, p: Record<string, unknown>) => Promise<boolean>;
}) {
  const [pending, setPending] = useState<{ mode: string; unit: string } | null>(null);
  const [reason, setReason] = useState("");
  // A new essay has no findings to apply: it is built beat by beat only.
  const walks = WALKS.filter(w => ov.modes.includes(w.mode) && ov.units.includes(w.unit)
    && (inst.kind !== "new" || w.mode === "beats"));
  const current = `${inst.construction_mode}/${inst.unit}`;
  const mid = inst.step === "construction";
  const choose = (mode: string, unit: string, why: string) =>
    run("unit", { phase: "construction", mode, unit, reason: why });
  return (
    <div className="wf-walk">
      <label className="wf-field">How construction will walk
        <select value={pending ? `${pending.mode}/${pending.unit}` : current} aria-label="How construction will walk" disabled={busy}
          onChange={async e => {
            const [mode, unit] = e.target.value.split("/");
            if (`${mode}/${unit}` === current) { setPending(null); return; }
            if (mid) { setPending({ mode, unit }); return; }
            await choose(mode, unit, BEFORE_CONSTRUCTION);
          }}>
          {!walks.some(w => `${w.mode}/${w.unit}` === current) &&
            <option value={current}>{walkLabel(inst.construction_mode, inst.unit)}</option>}
          {walks.map(w => <option key={`${w.mode}/${w.unit}`} value={`${w.mode}/${w.unit}`}>{w.label}</option>)}
        </select>
      </label>
      {pending && <div className="devedit-actions">
        <input className="wf-input wide" placeholder="Why switch now?" value={reason}
          aria-label="Why switch how construction walks" onChange={e => setReason(e.target.value)} />
        <button className="pill on" disabled={busy || !reason.trim()} onClick={async () => {
          if (await choose(pending.mode, pending.unit, reason)) { setPending(null); setReason(""); }
        }}>Switch</button>
        <button className="pill" disabled={busy} onClick={() => { setPending(null); setReason(""); }}>Cancel</button>
      </div>}
    </div>
  );
}

const money = (n?: number) => `$${(n || 0).toFixed(2)}`;
const usageLine = (u: Usage) => !u || !u.turns ? "no model turns" :
  `${u.turns} turns · in ${(u.input || 0).toLocaleString()} (cached ${(u.cached || 0).toLocaleString()}) · out ${(u.output || 0).toLocaleString()} · ${money(u.dollars)} billed · ~${money(u.est_subscription)} subscription`;
const short = (f: string) => f.replace(/\.md$/, "");

// The engine writes Markdown (bold, numbered lists); the page shows it
// formatted, never as raw asterisks. markdownToHtml escapes everything first.
function Said({ text, className = "" }: { text: string; className?: string }) {
  const html = useMemo(() => markdownToHtml(text), [text]);
  return <div className={`wf-md ${className}`} dangerouslySetInnerHTML={{ __html: html }} />;
}

// ------------------------------------------------------------------ landing

// Landing: the ruled units written into the essay file and pushed to its
// Doc tab (workflow/landing.py). They land when a step that rules text
// ends, or on Land; a unit whose original text is gone from the file
// waits for the author here, with both texts.
function LandingCard({ v, run, busy }: { v: View; run: (m: string, p: Record<string, unknown>) => Promise<boolean>; busy: boolean }) {
  const L = v.landing;
  if (!L || (!L.landed && !L.waiting && !L.needs_owner.length && !L.last && !v.landed)) return null;
  const preview = v.landed && v.landed.dry_run ? v.landed.units.filter(u => u.status === "land") : [];
  return <div className="card">
    <div className="card-head"><span>Landing in {short(v.instance.file)}</span>
      <span className="muted">{L.landed} landed · {L.waiting} wait for the step's end · {L.needs_owner.length} need you</span></div>
    {L.file_changed && !L.last && <p className="muted">The file has changed since construction began; units are matched by their own text, so your edits stay.</p>}
    {v.landed && !v.landed.dry_run && <p>{v.landed.note}</p>}
    {!v.landed && L.last && <p className="muted">Last landing ({L.last.trigger}, {L.last.created_at.slice(0, 16).replace("T", " ")}): {L.last.note}</p>}
    <div className="devedit-actions">
      {/* One primary action per screen: the step's own (top of the page).
          Landing happens at the step's end anyway, so Land now is plain. */}
      <button className="pill" disabled={busy || !L.waiting} onClick={() => void run("land", {})}>Land now</button>
      <button className="pill" disabled={busy || !L.waiting} onClick={() => void run("land", { dry_run: true })}>Preview</button>
    </div>
    {preview.length > 0 && <>
      <p className="muted">Would land:</p>
      {preview.map(u => <div key={`${u.step}${u.stretch}${u.label}`}><b>{STEP_WORDS[u.step]} {u.label}</b><Diff before={u.original} after={u.new} /></div>)}
    </>}
    {L.needs_owner.map(u => <div key={`${u.step}${u.stretch}${u.label}`} className="card muted">
      <b>{STEP_WORDS[u.step]} {u.label} — not landed:</b> {u.reason}.
      {u.insert ? <div className="wf-change">
          <div className="muted wf-where">Added {whereWords(u.insert)}; nothing is removed:</div>
          <p className="devedit-diff wf-diff"><ins className="add">{u.new}</ins></p></div>
        : <Diff before={u.original} after={u.new} />}
      <button className="pill" disabled={busy} onClick={() => void run("leave", { label: u.label })}>Leave as the file has it</button>
    </div>)}
  </div>;
}

// ------------------------------------------------------------------ diff

export { diffWords };

// With `viewKey`, a row of three tabs above the text (owner, 2026-11-30:
// "flip between diff view and final view and original view, and default to
// the diff view"): Changes (the diff), Final (the new text, clean) and
// Original. The choice is a personal setting kept in browser storage per
// unit (`authorlm.wf.textView.<ms>.<instance>.<label>`), so it survives a
// reload; the default, Changes, is stored as nothing.
type TextView = "diff" | "final" | "original";

// A rewrite, not an edit: less than 40% of the words stayed. Marked word by
// word it reads as soup (the author's walk of The Two Trees, 2026-12-11),
// so Changes shows the old text struck and the new text whole, one under
// the other, and Edit… opens it as one <<old>>{{new}} pair.
const REWRITE_KEPT = 0.4;
export function isRewrite(pieces: [number, string][]): boolean {
  let kept = 0, all = 0;
  for (const [op, s] of pieces) { const n = s.trim().split(/\s+/).filter(Boolean).length; all += n; if (op === 0) kept += n; }
  return all > 12 && kept / all < REWRITE_KEPT;
}
export function editMarks(before: string, after: string): string {
  const pieces = diffWords(before, after);
  return isRewrite(pieces) && before && after ? toMarked([[-1, before], [1, after]]) : toMarked(pieces);
}
const TEXT_VIEWS: [TextView, string][] = [["diff", "Changes"], ["final", "Final"], ["original", "Original"]];
function Diff({ before, after, viewKey }: { before: string; after: string; viewKey?: string }) {
  const pieces = useMemo(() => diffWords(before, after), [before, after]);
  const read = (): TextView => { const r = viewKey ? recall(viewKey) : ""; return r === "final" || r === "original" ? r : "diff"; };
  const [view, setViewState] = useState<TextView>(read);
  useEffect(() => { setViewState(read()); }, [viewKey]);  // eslint-disable-line react-hooks/exhaustive-deps
  const setView = (v: TextView) => { if (viewKey) remember(viewKey, v === "diff" ? "" : v); setViewState(v); };
  const shown = viewKey ? view : "diff";
  return <>
    {viewKey && <div className="wf-textview" role="tablist" aria-label="Show the text as">
      {TEXT_VIEWS.map(([v, words]) => <button key={v} role="tab" aria-selected={shown === v}
        className={`wf-textview-tab${shown === v ? " on" : ""}`} onClick={() => setView(v)}>{words}</button>)}</div>}
    {shown === "final" ? <p className="devedit-diff wf-diff">{after || <i className="muted">(empty)</i>}</p>
      : shown === "original" ? <p className="devedit-diff wf-diff">{before || <i className="muted">(empty)</i>}</p>
      : isRewrite(pieces) && before && after ? <div className="wf-rewrite">
          <p className="devedit-diff wf-diff"><span className="muted">Was: </span><del className="del">{before}</del></p>
          <p className="devedit-diff wf-diff"><span className="muted">Now: </span><ins className="add">{after}</ins></p></div>
      : <p className="devedit-diff wf-diff">{pieces.map(([op, s], k) =>
          op === 0 ? <span key={k}>{s}</span> : op < 0 ? <del key={k} className="del">{s}</del> : <ins key={k} className="add">{s}</ins>)}</p>}
  </>;
}

// --------------------------------------------------- the form edited in place

// The unit form's diff made editable (owner, 2026-11-28: "support editing
// inline in the UI control instead of a separate text box … I'd like to
// continue to see the formatting when I edit … show the forms as the
// <<>>{{}} we do in the google doc"). The state is the marked text
// (formMarks.ts); after every change the page re-renders it and puts the
// caret back, so the screen and the save never drift. Enter, paste,
// collapsed Backspace/Delete and undo are done here; anything else the
// browser does (typing, autocorrect, a selection typed over) is read back
// from the DOM and redone by the rule (applyEdit).

// The text the DOM shows, and the caret's place in it. A browser-made
// <br> or block is a newline; the <br data-end> renderHtml adds is not.
function readDom(root: HTMLElement): { text: string; caret: number | null } {
  const sel = window.getSelection();
  const fn = sel && sel.rangeCount ? sel.focusNode : null, fo = sel ? sel.focusOffset : 0;
  let text = "", caret: number | null = null;
  const walk = (n: Node) => {
    if (n.nodeType === Node.TEXT_NODE) {
      if (n === fn) caret = text.length + fo;
      text += (n as Text).data;
      return;
    }
    const el = n as HTMLElement;
    if (el.nodeName === "BR") { if (!el.hasAttribute("data-end")) text += "\n"; return; }
    if (el !== root && /^(DIV|P)$/.test(el.nodeName) && text && !text.endsWith("\n")) text += "\n";
    el.childNodes.forEach((c, i) => { if (n === fn && i === fo) caret = text.length; walk(c); });
    if (n === fn && fo >= el.childNodes.length) caret = text.length;
  };
  walk(root);
  return { text, caret };
}

function selectionRange(root: HTMLElement): [number, number] | null {
  const sel = window.getSelection();
  if (!sel || !sel.rangeCount || !root.contains(sel.anchorNode)) return null;
  const at = (node: Node, offset: number) => {
    const r = document.createRange();
    r.setStart(root, 0); r.setEnd(node, offset);
    const frag = document.createElement("div");
    frag.appendChild(r.cloneContents());
    return readDomOf(frag);
  };
  const a = at(sel.anchorNode!, sel.anchorOffset), b = at(sel.focusNode!, sel.focusOffset);
  return a <= b ? [a, b] : [b, a];
}
function readDomOf(el: HTMLElement): number {
  let n = 0;
  const walk = (x: Node) => {
    if (x.nodeType === Node.TEXT_NODE) { n += (x as Text).data.length; return; }
    if (x.nodeName === "BR") { if (!(x as HTMLElement).hasAttribute("data-end")) n += 1; return; }
    x.childNodes.forEach(walk);
  };
  walk(el);
  return n;
}

function placeCaret(root: HTMLElement, pos: number): void {
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  let left = pos, node: Text | null = null;
  for (let t = walker.nextNode() as Text | null; t; t = walker.nextNode() as Text | null) {
    node = t;
    if (left <= t.data.length) break;
    left -= t.data.length;
  }
  const r = document.createRange();
  if (node) r.setStart(node, Math.min(left, node.data.length)); else r.setStart(root, 0);
  r.collapse(true);
  const sel = window.getSelection();
  sel?.removeAllRanges(); sel?.addRange(r);
}

function FormEditor({ value, onChange, label, onSave }: {
  value: string; onChange: (v: string) => void; label: string; onSave: () => void;
}) {
  const ref = useRef<HTMLDivElement>(null);
  const caret = useRef<number | null>(null);
  const shown = useRef<string | null>(null);
  const undo = useRef<string[]>([]);
  const redo = useRef<string[]>([]);
  const composing = useRef(false);
  const live = useRef(value);
  live.current = value;
  // The parent's callbacks through refs, so the listeners are bound once
  // and a re-render never pulls focus back from the Save button.
  const cb = useRef({ onChange, onSave });
  cb.current = { onChange, onSave };
  const rule = useId();
  const set = useCallback((e: Edited) => {
    if (e.text !== live.current) { undo.current.push(live.current); if (undo.current.length > 200) undo.current.shift(); redo.current = []; }
    caret.current = e.caret;
    shown.current = null;                       // re-render even when only the DOM drifted
    live.current = e.text;
    cb.current.onChange(e.text);
  }, []);
  useLayoutEffect(() => {
    const el = ref.current;
    if (!el || shown.current === value) return;
    el.innerHTML = renderHtml(value);
    shown.current = value;
    if (caret.current !== null && document.activeElement === el) placeCaret(el, caret.current);
  });
  useEffect(() => { ref.current?.focus(); }, []);
  useEffect(() => {
    const el = ref.current!;
    const step = (from: React.MutableRefObject<string[]>, to: React.MutableRefObject<string[]>) => {
      const prev = from.current.pop();
      if (prev === undefined) return;
      to.current.push(live.current);
      caret.current = prev.length; shown.current = null; live.current = prev; cb.current.onChange(prev);
    };
    const onBefore = (e: InputEvent) => {
      if (composing.current || e.isComposing) return;
      const t = e.inputType;
      if (t === "historyUndo" || t === "historyRedo") {
        e.preventDefault(); step(t === "historyUndo" ? undo : redo, t === "historyUndo" ? redo : undo); return;
      }
      const range = selectionRange(el);
      if (!range) return;
      const [a, b] = range;
      const put = (s: string) => {
        e.preventDefault();
        const cut = deleteRange(live.current, a, b, !!s);
        set(insertAt(cut.text, cut.caret, s));
      };
      if (t === "insertParagraph" || t === "insertLineBreak") put("\n");
      else if (t === "insertFromPaste" || t === "insertFromDrop") put((e.dataTransfer?.getData("text/plain") || "").replace(/\r\n?/g, "\n"));
      else if (a === b && t === "deleteContentBackward") { e.preventDefault(); set(backspace(live.current, a)); }
      else if (a === b && t === "deleteContentForward") { e.preventDefault(); set(forwardDelete(live.current, a)); }
      // A selection typed over or deleted is done by the rule here, not
      // left to the browser: after select-all the browser's DOM could keep
      // a mark's empty span, and the typing landed inside it.
      else if (a !== b && (t === "insertText" || t === "insertReplacementText")) put(e.data || e.dataTransfer?.getData("text/plain") || "");
      else if (a !== b && t.startsWith("delete")) { e.preventDefault(); set(deleteRange(live.current, a, b)); }
    };
    const onInput = () => {
      if (composing.current) return;
      const { text, caret: c } = readDom(el);
      if (text === live.current) { shown.current = null; caret.current = c; cb.current.onChange(text); return; }
      set(applyEdit(live.current, text, c ?? undefined));
    };
    const onKey = (e: KeyboardEvent) => {
      const mod = e.metaKey || e.ctrlKey;
      // Select all selects this box's text, never the page around it.
      if (mod && e.key.toLowerCase() === "a") {
        e.preventDefault();
        const r = document.createRange(); r.selectNodeContents(el);
        const sel = window.getSelection(); sel?.removeAllRanges(); sel?.addRange(r);
      } else if (mod && e.key.toLowerCase() === "z") { e.preventDefault(); step(e.shiftKey ? redo : undo, e.shiftKey ? undo : redo); }
      else if (mod && e.key === "Enter") { e.preventDefault(); cb.current.onSave(); }
    };
    const start = () => { composing.current = true; };
    const end = () => { composing.current = false; onInput(); };
    el.addEventListener("beforeinput", onBefore);
    el.addEventListener("input", onInput);
    el.addEventListener("keydown", onKey);
    el.addEventListener("compositionstart", start);
    el.addEventListener("compositionend", end);
    return () => {
      el.removeEventListener("beforeinput", onBefore); el.removeEventListener("input", onInput);
      el.removeEventListener("keydown", onKey);
      el.removeEventListener("compositionstart", start); el.removeEventListener("compositionend", end);
    };
  }, [set]);
  return <>
    <div ref={ref} className="devedit-diff wf-diff fm-edit" contentEditable suppressContentEditableWarning
      role="textbox" aria-multiline="true" aria-label={label} aria-describedby={rule} tabIndex={0}
      spellCheck autoCapitalize="sentences" />
    <div className="muted" id={rule}>{EDIT_RULE}</div>
  </>;
}

// Where an insert or a move goes in, in words.
function whereWords(a: { where?: string; quote?: string } | null | undefined): string {
  const q = (a?.quote || "").replace(/\s+/g, " ");
  const short = q.length > 70 ? `${q.slice(0, 67)}…` : q;
  return a?.where === "start" ? "at the start of the essay" : a?.where === "end" ? "at the end of the essay"
    : a?.where === "before" ? `before the paragraph opening “${short}”` : a?.where === "after" ? `after the paragraph opening “${short}”`
    : "after this paragraph";
}

// The text a replace leaves of the unit: the whole unit's new text, or the
// unit with its quoted passage replaced.
function replaced(before: string, c: Change): string {
  if (!c.original) return c.text;
  const i = before.indexOf(c.original);
  return i < 0 ? c.text : before.slice(0, i) + c.text + before.slice(i + c.original.length);
}

// The unit's text once a form's changes are made, for a form that sends
// changes instead of the whole unit (its `proposed` is empty): each
// replace and cut is made where its original stands in the unit. An
// insert or a move puts text in another place, not in this unit, so it
// leaves the unit as it is. Edit… and Listen's "after" start from this.
function proposedText(before: string, form: Form | undefined): string {
  if (!form) return before;
  if (form.proposed) return form.proposed;
  let text = before;
  for (const c of form.changes || []) {
    if (c.kind === "replace") text = replaced(text, c);
    else if (c.kind === "cut" && c.original && text.includes(c.original))
      text = text.replace(c.original, "").replace(/ {2,}/g, " ").trim();
  }
  return text;
}

// One change, laid out by its kind (owner, 2026-11-27: "I can't eyeball
// what has been changed easily"): a replace as before and after, an insert
// with its place and the new text in green, a cut struck, a move in both
// places. The same diff colours as every form.
function ChangeView({ c, before }: { c: Change; before: string }) {
  const orig = c.original || before;
  if (c.kind === "replace") return <Diff before={before || orig} after={before ? replaced(before, c) : c.text} />;
  if (c.kind === "insert") return <div className="wf-change">
    <div className="muted wf-where">Inserted {whereWords(c.where ? c : null)}; nothing is removed.</div>
    <p className="devedit-diff wf-diff"><ins className="add">{c.text}</ins></p></div>;
  if (c.kind === "cut") return <div className="wf-change">
    <div className="muted wf-where">Cut: this comes out of the essay.</div>
    <p className="devedit-diff wf-diff"><del className="del">{orig}</del></p></div>;
  return <div className="wf-change">
    <div className="muted wf-where">Moved from here…</div>
    <p className="devedit-diff wf-diff"><del className="del">{orig}</del></p>
    <div className="muted wf-where">…and put in {whereWords(c.where ? c : { where: "end" })}:</div>
    <p className="devedit-diff wf-diff"><ins className="add">{c.text || orig}</ins></p></div>;
}

const KIND_WORDS: Record<string, string> = { replace: "Replace", insert: "Insert", cut: "Cut", move: "Move" };

// A form made of changes rather than the unit rewritten whole.
function isChanges(unit: Unit, changes: Change[]): boolean {
  if (unit.kind === "plan") return false;
  if (unit.beat && (unit.kind === "insert" || unit.kind === "paragraph")) return true;
  return changes.length > 0 && !(changes.length === 1 && changes[0].kind === "replace" && !changes[0].original);
}

function Changes({ unit, changes }: { unit: Unit; changes: Change[] }) {
  return <>{changes.map((c, k) => <div key={k}>
    <div className="wf-kind"><span className={`wf-kind-tag ${c.kind}`}>{KIND_WORDS[c.kind] || c.kind}</span></div>
    <ChangeView c={unit.anchor && c.kind === "insert" && !c.where ? { ...c, ...unit.anchor } : c} before={unit.before} />
  </div>)}</>;
}

// ---------------------------------------------------------------- listen

// The same voices as the audiobook page's drop-down (the Mac `say` voices
// from /api/voices), plus the browser's own speech (Q17). Never ElevenLabs.
const VOICE_KEY = "authorlm.workflowVoice";
const BROWSER = "browser";
const VOICE_EVENT = "authorlm-workflow-voice";
const workflowVoice = () => recall(VOICE_KEY);

// Whether a model turn's end pings (ping.ts): a personal setting, kept in
// browser storage (`authorlm.wf.ping`).
export function WorkflowPingPicker() {
  const [mode, setMode] = useState<PingMode>(pingMode());
  const denied = mode === "notify" && typeof Notification !== "undefined" && Notification.permission === "denied";
  return <>
    <select className="voice-pick" value={mode} aria-label="Ping when a turn is ready"
      onChange={e => { const m = e.target.value as PingMode; setPingMode(m); setMode(m); }}>
      <option value="sound">Sound</option>
      <option value="notify">Sound and notification</option>
      <option value="off">Off</option>
    </select>
    <button className="pill" onClick={testPing}>Test</button>
    {denied && <span className="muted"> Notifications are blocked for this site in the browser's settings.</span>}
  </>;
}

export function WorkflowVoicePicker({ manuscript }: { manuscript: string }) {
  const [voices, setVoices] = useState<{ current: string; choices: string[]; missing: string[] } | null>(null);
  const [chosen, setChosen] = useState(workflowVoice());
  useEffect(() => {
    let live = true;
    fetch(`/api/voices?m=${encodeURIComponent(manuscript)}`).then(r => r.json())
      .then(v => { if (live) setVoices(v.choices ? v : { current: "", choices: [], missing: [] }); })
      .catch(() => { if (live) setVoices({ current: "", choices: [], missing: [] }); });
    return () => { live = false; };
  }, [manuscript]);
  const pick = (v: string) => { remember(VOICE_KEY, v); setChosen(v); window.dispatchEvent(new Event(VOICE_EVENT)); };
  if (!voices) return null;
  const value = chosen === BROWSER || voices.choices.includes(chosen) ? chosen : (voices.current || BROWSER);
  return (
    <select className="voice-pick" value={value} aria-label="Voice for Listen" onChange={e => pick(e.target.value === voices.current ? "" : e.target.value)}>
      {voices.choices.map(v => {
        const missing = voices.missing.includes(v);
        return <option key={v} value={v} disabled={missing}>{v}{v === voices.current ? " (preview voice)" : ""}{missing ? " — not installed" : ""}</option>;
      })}
      <option value={BROWSER}>Browser voice</option>
    </select>
  );
}

// The listen controls follow the unit's kind. A text unit (a paragraph, a
// section, a filter unit, a wrap-up item) offers before, reason and after
// in their combinations, showing only those it has text for; a beat's plan
// is not essay prose and has no before, so it offers one quiet Listen that
// reads the plan (owner, 2026-11-27: "I get these weird controls in the
// beat one ... like reason and before and after ... it doesn't make sense
// when we're discussing a beat").
const TEXT_PARTS: [string, string[]][] = [
  ["Reason + after", ["reason", "after"]],
  ["Before + reason + after", ["before", "reason", "after"]],
  ["Before", ["before"]], ["Reason", ["reason"]], ["After", ["after"]],
];
const PLAN_PARTS: [string, string[]][] = [["Listen", ["after"]]];

// One Listen button (owner approved, 2026-11-30: six Listen buttons over
// three rows become one): with several parts to read it opens a menu of the
// same choices, Stop among them; with one part it plays at once. While
// something plays or is prepared, Stop also sits beside it. Whether the
// menu is open is kept in browser storage per unit (`menuKey`,
// `authorlm.wf.listenMenu.<ms>.<instance>.<label>`), so it survives a
// reload; choosing an item closes it.
function ListenBar({ before, reason, after, manuscript, plan = false, menuKey }: { before: string; reason: string; after: string; manuscript: string; plan?: boolean; menuKey: string }) {
  const audioEpoch = useAudioEpoch();
  const [busy, setBusy] = useState("");
  const [menu, setMenu] = useOpen(menuKey, false);
  const [playing, setPlaying] = useState(false);
  const [url, setUrl] = useState("");
  const [error, setError] = useState("");
  const player = useRef<HTMLAudioElement>(null);
  useEffect(() => { if (url) void player.current?.play().catch(() => {}); return () => { if (url) URL.revokeObjectURL(url); }; }, [url]);
  useEffect(() => () => { try { speechSynthesis.cancel(); } catch { /* none */ } }, []);
  const words: Record<string, [string, string]> = {
    before: ["Before.", before], reason: ["The reason.", reason], after: [plan ? "The plan." : "After.", after],
  };
  // Only the parts with text to read: a part with nothing in it is not shown.
  const parts = (plan ? PLAN_PARTS : TEXT_PARTS).filter(([, which]) => which.some(w => words[w][1].trim()));
  const play = async (label: string, which: string[]) => {
    const segs = which.filter(w => words[w][1].trim());
    if (!segs.length) return;
    setError(""); setUrl("");
    const voice = workflowVoice();
    if (voice === BROWSER) {
      try {
        speechSynthesis.cancel();
        const all = segs.flatMap(w => words[w]).map(t => new SpeechSynthesisUtterance(t));
        all[all.length - 1].onend = () => setPlaying(false);
        all.forEach(u => speechSynthesis.speak(u));
        setPlaying(true);
      } catch { setError("This browser cannot speak."); }
      return;
    }
    setBusy(label);
    try {
      const markdown = segs.map(w => `${words[w][0]}\n\n${words[w][1]}`).join("\n\n");
      const response = await fetch("/api/try-text", {
        method: "POST", headers: { "Content-Type": "application/json", "X-AuthorLM": "1" },
        body: JSON.stringify({ markdown, voice: voice || undefined, manuscript }),
      });
      if (!response.ok) throw new Error((await response.json().catch(() => ({}))).error || "Could not read it aloud.");
      setUrl(URL.createObjectURL(await response.blob()));
      setPlaying(true);
    } catch (err) { setError((err as Error).message); }
    finally { setBusy(""); }
  };
  const stop = () => { try { speechSynthesis.cancel(); } catch { /* none */ } player.current?.pause(); setUrl(""); setPlaying(false); };
  const pick = (label: string, which: string[]) => { setMenu(false); void play(label, which); };
  if (!parts.length) return null;
  const single = parts.length === 1;
  return (
    <div className="wf-listen">
      <div className="wf-listen-row">
        {single
          ? <button className="pill" disabled={!!busy} onClick={() => void play(parts[0][0], parts[0][1])}>{busy ? "Preparing…" : "▶ Listen"}</button>
          : <button className="pill wf-listen-menu-btn" aria-haspopup="menu" aria-expanded={menu} disabled={!!busy}
              onClick={() => setMenu(!menu)}>{busy ? `Preparing ${busy.toLowerCase()}…` : <>▶ Listen <span aria-hidden="true">{menu ? "▴" : "▾"}</span></>}</button>}
        {(playing || !!busy) && <button className="pill" onClick={stop}>■ Stop</button>}
      </div>
      {!single && menu && <div className="wf-listen-menu" role="menu" aria-label="Listen to">
        {parts.map(([label, which]) => <button key={label} role="menuitem" className="wf-listen-item" onClick={() => pick(label, which)}>▶ {label}</button>)}
        <button role="menuitem" className="wf-listen-item" onClick={() => { setMenu(false); stop(); }}>■ Stop</button>
      </div>}
      {url && <audio key={audioEpoch} ref={player} src={url} controls aria-label="Read aloud" onEnded={() => setPlaying(false)} />}
      {error && <span className="bad">{error}</span>}
    </div>
  );
}

// -------------------------------------------------------------- estimate

// Q6: "A billed engine shows its estimated cost when chosen". Asked of the
// server (workflow_page.estimate) whenever a billed engine is picked.
function CostEstimate({ transport, engine, model, essay, id }: { transport: Transport; engine: string; model: string; essay?: string; id?: string }) {
  const [e, setE] = useState<Estimate | null>(null);
  useEffect(() => {
    let live = true;
    if (!engine) { setE(null); return; }
    transport.request<Estimate>("estimate", { engine, model, essay: essay || "", id: id || "" })
      .then(r => { if (live) setE(r); }).catch(() => { if (live) setE(null); });
    return () => { live = false; };
  }, [transport, engine, model, essay, id]);
  if (!e || !e.billed) return null;
  return <div className="muted wf-estimate">{e.engine}{e.model ? ` (${e.model})` : ""} is billed. {e.total != null
    ? `Estimated ${money(e.total)} for the whole walk: about ${e.turns} turns at ~${money(e.per_turn ?? 0)} each (${(e.input_per_turn || 0).toLocaleString()} tokens in, ${e.output_per_turn} out, uncached; a floor).`
    : `No estimate: ${e.why}.`}</div>;
}

// ------------------------------------------------------------ discussion

// Seconds since a running job began, ticking between polls.
function useElapsed(job: Job | null): number {
  const [now, setNow] = useState(() => Date.now());
  const [seen, setSeen] = useState(() => Date.now());
  useEffect(() => { setSeen(Date.now()); setNow(Date.now()); }, [job?.id, job?.elapsed]);
  useEffect(() => {
    if (job?.state !== "running") return;
    const t = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(t);
  }, [job?.state, job?.id]);
  if (!job) return 0;
  return job.state === "running" ? job.elapsed + Math.max(0, (now - seen) / 1000) : job.elapsed;
}

// A conversation with the engine, under the letter or under one unit
// (owner, 2026-11-27: "I expected that when I hit send, my message would
// remain there and I would get a response from the engine"). The message
// shows at once, from the running turn on the server (`job.params.text`),
// with "thinking…" and its time, so it survives a reload; the reply takes
// its place in the thread when the turn ends. The unsent draft is kept
// until the server has taken it (see the header).
// Under a unit (`openKey` set) the discussion folds behind "Discuss…"
// (owner approved, 2026-11-30: the box was open on every card). It is open
// by default once there is something in it: a message, a turn running or
// failed, or an unsent draft; folded, the button counts the messages.
// Opening or closing it is kept in browser storage per unit (`openKey`,
// `authorlm.wf.discussOpen.<ms>.<instance>.<label>`), so it survives a
// reload. The letter's discussion has no `openKey` and is always open.
function Discussion({ items, job, mine, send, run, dismiss, busy, draftKey, placeholder, openKey, children }: {
  items: Said[]; job: Job | null; mine: (j: Job) => boolean; send: (text: string) => Promise<boolean>;
  run: (m: string, p: Record<string, unknown>) => Promise<boolean>; dismiss: () => void;
  busy: boolean; draftKey: string; placeholder: string; openKey?: string; children?: ReactNode;
}) {
  const [draft, setDraftState] = useState(() => recall(draftKey));
  const setDraft = (d: string) => { remember(draftKey, d); setDraftState(d); };
  useEffect(() => { setDraftState(recall(draftKey)); }, [draftKey]);
  const [sending, setSending] = useState(false);
  const ours = job && mine(job) ? job : null;
  const elapsed = useElapsed(ours);
  const said = String(ours?.params?.text ?? "");
  // A draft counts as it stood when the page loaded, not as it is typed: a
  // default that followed the box would fold it under the caret once its
  // last character is deleted.
  const hadDraft = useMemo(() => !!recall(draftKey).trim(), [draftKey]);
  const [shown, setShown] = useOpen(openKey || "", items.length > 0 || !!ours || hadDraft);
  if (openKey && !shown) return <div className="wf-discuss wf-discuss-folded">
    <button className="pill wf-discuss-open" aria-expanded={false} onClick={() => setShown(true)}>
      Discuss…{items.length ? ` (${items.length} message${items.length === 1 ? "" : "s"})` : ""}</button>
  </div>;
  return <div className="wf-discuss">
    {openKey && <button className="wf-fold wf-discuss-close" aria-expanded={true} onClick={() => setShown(false)}>
      <span className="wf-fold-title"><span aria-hidden="true">▾</span> Discussion</span></button>}
    {items.map(d => <div key={d.seq} className={`wf-turn${d.earlier ? " muted" : ""}`}>
      {d.earlier && <span className="muted">(about an earlier letter) </span>}
      {d.author && <p><b>You:</b> {d.author}</p>}{d.reply && <div className="wf-said"><b>Editor:</b><Said text={d.reply} /></div>}
      {d.revised && <p className="muted wf-revised">This reply revised the proposal above.</p>}</div>)}
    {ours &&<div className="wf-turn wf-pending">
      <p><b>You:</b> {said}</p>
      {ours.state === "running"
        ? <p className="muted wf-thinking"><b>Editor:</b> thinking… {clock(elapsed)}{ours.progress?.requests ? ` · ${ours.progress.requests} read request${ours.progress.requests === 1 ? "" : "s"}` : ""}</p>
        : <div><p className="bad">No reply: {ours.error}</p>
          <div className="devedit-actions">
            <button className="pill on" disabled={busy} onClick={() => void run(ours.method, ours.params)}>Send again</button>
            <button className="pill" disabled={busy} onClick={dismiss}>Dismiss</button>
          </div></div>}
    </div>}
    {children}
    <textarea className="devedit-edit wf-discuss-box" rows={rowsFor(draft || "", 2)} value={draft || ""} placeholder={placeholder}
      aria-label={placeholder} onChange={e => setDraft(e.target.value)} />
    <div className="devedit-actions">
      {/* Primary only once there is something to send, so an empty box
          under every unit does not compete with Accept. */}
      <button className={`pill${(draft || "").trim() ? " on" : ""}`} disabled={busy || sending || !(draft || "").trim()} onClick={async () => {
        setSending(true);
        try { if (await send((draft || "").trim())) setDraft(""); } finally { setSending(false); }
      }}>{sending ? "Sending…" : "Send"}</button>
      {busy && !sending && (draft || "").trim() && <span className="muted">A turn is running; send when it ends.</span>}
    </div>
  </div>;
}

// ------------------------------------------------------------- unit form

const BLURBS_SHOWN = 8;

// The server's gate in the author's words: once, capitalised, without the
// command-line hint (the page has the control) or the skip hint (Skip is in
// the panel below), and "a form waiting for you" said plainly.
function plainGate(gate: string, nextStep: string): string {
  let g = gate.replace(/;\s*skip with a reason[^;]*$/i, "").replace(/: choose it with '[^']*'/, ": choose the passes below")
    .replace(/ has a form waiting for you/g, " waits for you");
  if (!/\bwaits\b/i.test(g)) g = `${nextStep} waits: ${g}`;
  return g.charAt(0).toUpperCase() + g.slice(1);
}

function UnitForm({ unit, newEssay, blurbs, tags, manuscript, busy, run, showHidden, setShowHidden, job, inst, parentSaid = "", work, reasonFull = true }: {
  unit: Unit; newEssay: boolean; blurbs: Blurb[]; tags: string[]; manuscript: string; busy: boolean;
  run: (method: string, params: Record<string, unknown>) => Promise<boolean>;
  showHidden: boolean; setShowHidden: (v: boolean) => void; job: Job | null; inst: string;
  // The engine's note on the split paragraph this change belongs to: shown
  // once, on the paragraph's card, not again on each change.
  parentSaid?: string;
  // "Work pN" on the card of the unit it works (owner: "that button shows
  // up at the bottom instead of next to or on the same card as the P3
  // paragraph"): set by the walk for its next unworked unit.
  work?: { label: string; go: () => void };
  // A change of a split paragraph: its reason shows in full by default only
  // on the first change still waiting; on the others it is one folded line.
  reasonFull?: boolean;
}) {
  const form = unit.form;
  // An unsaved edit of this unit's form, in localStorage per manuscript,
  // instance and unit (`authorlm.wf.formEdit.<ms>.<instance>.<label>`, JSON
  // {seq, text}): half-made text, personal, not worth a link (owner's rule,
  // "Web page state survives a reload", 2026-11-21). A reload reopens the
  // editor with it while the form is the same one (same seq); Save or Cancel
  // clears it. `text` is the marked text for the in-place editor, the plain
  // text for the plain box.
  const editKey = `authorlm.wf.formEdit.${manuscript}.${inst}.${unit.label}`;
  const savedEdit = useMemo(() => {
    try {
      const d = JSON.parse(recall(editKey) || "null");
      return d && d.seq === (form?.seq ?? 0) && typeof d.text === "string" && unit.state === "pending" ? d.text as string : null;
    } catch { return null; }
  }, [editKey, form?.seq, unit.state]);
  const [mode, setMode] = useState<"" | "redo" | "edit" | "move">(savedEdit !== null ? "edit" : "");
  const [moveWhere, setMoveWhere] = useState("after");
  const [moveQuote, setMoveQuote] = useState("");
  const [ticked, setTicked] = useState<string[]>([]);
  const [free, setFree] = useState("");
  const [newBlurb, setNewBlurb] = useState("");
  const [text, setTextState] = useState(savedEdit ?? "");
  const setText = useCallback((t: string) => { remember(editKey, JSON.stringify({ seq: form?.seq ?? 0, text: t })); setTextState(t); }, [editKey, form?.seq]);
  const endEdit = () => { remember(editKey, ""); setMode(""); };
  // The form is edited in place in the Doc's notation, unless its text
  // already holds `<<`, `>>`, `{{` or `}}` (a TeX set): then the plain box.
  const inline = !hasReserved(unit.before) && !hasReserved(form?.proposed || "")
    && !hasReserved(form?.elsewhere?.before || "") && !hasReserved(form?.elsewhere?.after || "");
  const editText = inline ? savedText(text) : text;
  const pending = unit.state === "pending";
  const resolved = ["accepted", "rejected", "dropped", "edited", "passed"].includes(unit.state);
  const after = pending ? (form?.proposed || "") : (unit.text ?? "");
  const noOriginal = !unit.before.trim();
  // Footnote markers ([^RT3]) and links ([text](url)) are essay text,
  // not notes to the engine (matches core._bracketed).
  const bracket = /\[[^\]]*\]/.test(
    editText.replace(/\[\^[^\]\s]+\]:?|\[[^\]]*\]\([^)]*\)/g, ""));
  // Save sends the plain text: what the plain box holds, or the marked
  // text with its removed words dropped (formMarks.savedText).
  // Two ways out of an edit with a bracket: send it back to the engine
  // to answer the [notes], or keep the text exactly as written (`as_is`).
  // With no bracket there is only "Keep my text".
  const saveEdit = async (asIs = false) => {
    if (busy || !editText.trim()) return;
    if (await run("act", { label: unit.label, action: "edit", text: editText, ...(asIs ? { as_is: true } : {}) })) endEdit();
  };
  const visible = blurbs.filter(b => showHidden || !b.hidden);
  const [moreBlurbs, setMoreBlurbs] = useState(false);
  // The discussion since the form the author sees: what "Redo with this
  // discussion" hands the engine (workflow_page.act, with_discussion).
  const thread = unit.thread || [];
  const fresh = thread.filter(d => d.seq > (form?.seq || 0));
  const canRedo = ["pending", "passed", "open"].includes(unit.state);
  const [withTalk, setWithTalk] = useState(true);
  const title = unit.kind === "plan" ? `Beat ${unit.beat}: plan`
    : unit.kind === "leftover" ? `Beat ${unit.beat}: left over, old paragraph ${unit.n}`
    : unit.kind === "cover" ? `Left standing: old paragraph ${unit.n}`
    : unit.kind === "change" ? `${unit.parent}: change ${unit.n}`
    : unit.beat ? `Beat ${unit.beat}: ${unit.kind === "paragraph" ? `new paragraph ${unit.n}` : "new text"}`
    : unit.label.startsWith("w:") ? `${unit.kind} ${unit.label.split(":")[2]}${unit.file ? ` in ${unit.file}` : ""}` : `${unit.kind} ${unit.n ?? unit.label}`;
  const changes = (pending ? form?.changes : unit.applied) || [];
  const byChanges = !unit.merged && !unit.label.startsWith("w:") && isChanges(unit, changes);
  const firstKind = (form?.changes || [])[0]?.kind;
  // The author's own changes on a unit with an original (not a wrap-up item).
  const canCut = !!unit.before && !unit.label.startsWith("w:") && unit.kind !== "change" && ["pending", "open", "passed"].includes(unit.state);
  const kept = unit.kind === "leftover" || unit.kind === "cover";
  // A wrap-up item with no proposed text (a removed passage the engine
  // would leave out, a term to check) waits for the author's word: its
  // reason shows and one click rules it (workflow_page.act allows reject
  // on an open wrap-up item; it changes nothing in the essay). The button
  // says Accept (owner: "Accept is the best"): the author agrees with it.
  const wOpen = unit.state === "open" && unit.label.startsWith("w:");
  // The engine's note on a split paragraph covers all its changes, and
  // each change's card shows the reason above its text, so the note folds
  // to its first line here and is not repeated on the changes.
  // Opening it is a personal setting: browser storage, per unit.
  const [noteOpen, setNoteOpen] = useOpen(`authorlm.wf.splitNote.${manuscript}.${inst}.${unit.label}`, false);
  // The changes of a split paragraph often carry the same long reason
  // (owner approved, 2026-11-30): in full on the first change waiting, one
  // folded line on the others. Opening or closing it is kept in browser
  // storage per unit (`authorlm.wf.reasonOpen.<ms>.<instance>.<label>`).
  const [reasonOpen, setReasonOpen] = useOpen(`authorlm.wf.reasonOpen.${manuscript}.${inst}.${unit.label}`, reasonFull);
  if (unit.state === "split") return <div className="card wf-unit split" id={`unit-${unit.label}`}>
    <div className="card-head"><span>{title}</span><span className="state">{STATE_WORDS.split}</span></div>
    <p className="muted">{(unit.children || []).length} changes proposed here, each its own form below{form?.reason && !(unit.children || []).length ? `: ${form.reason}` : "."}</p>
    {form?.text && <div className="wf-note">
      <button className="wf-fold" aria-expanded={noteOpen} onClick={() => setNoteOpen(!noteOpen)}>
        <span className="wf-fold-title"><span aria-hidden="true">{noteOpen ? "▾" : "▸"}</span> The engine's note</span>
        {!noteOpen && <span className="muted wf-fold-peek">{plainLine(form.text)}</span>}</button>
      {noteOpen && <Said className="muted wf-said" text={form.text} />}</div>}
    <div className="devedit-actions"><button className="pill" disabled={busy} onClick={() => void run("reopen", { label: unit.label })}>Propose this paragraph again</button></div>
  </div>;
  return (
    <div className={`card wf-unit ${unit.state}${work ? " next" : ""}`} id={`unit-${unit.label}`}>
      <div className="card-head"><span>{title}</span><span className={`state${resolved ? " done" : ""}`}>{wOpen ? "waiting for you"
        : unit.label.startsWith("w:removed:") && unit.state === "rejected" ? "left out" : STATE_WORDS[unit.state] || unit.state}</span>
        {form?.engine && <span className="muted">{form.engine}{form.model ? ` (${form.model})` : ""}</span>}</div>
      {pending && form && <>
        {/* The reason sits above the new text (Q16). */}
        {unit.parent && form.reason
          ? <div className={`wf-reason wf-reason-folds${reasonOpen ? "" : " folded"}`}>
              <button className="wf-fold wf-reason-fold" aria-expanded={reasonOpen} onClick={() => setReasonOpen(!reasonOpen)}>
                <span className="wf-fold-title"><span aria-hidden="true">{reasonOpen ? "▾" : "▸"}</span> Reason</span>
                {!reasonOpen && <span className="wf-fold-peek wf-line-peek">{plainLine(form.reason)}</span>}</button>
              {reasonOpen && <div className="wf-reason-text">{form.reason}</div>}</div>
          : <div className="wf-reason"><b>Reason:</b> {form.reason || <i className="muted">(none given)</i>}</div>}
        {form.text && form.text !== parentSaid && (form.reason
          ? <div className="wf-note">
              <button className="wf-fold" aria-expanded={noteOpen} onClick={() => setNoteOpen(!noteOpen)}>
                <span className="wf-fold-title"><span aria-hidden="true">{noteOpen ? "▾" : "▸"}</span> The engine's note</span>
                {!noteOpen && <span className="muted wf-fold-peek">{plainLine(form.text)}</span>}</button>
              {noteOpen && <Said className="muted wf-said" text={form.text} />}</div>
          : <Said className="muted wf-said" text={form.text} />)}
        {form.elsewhere && <div className="bad">This change is to another paragraph, not this one. Accept and Edit change that paragraph, shown below; Reject leaves both as they are.</div>}
        {form.unapplied && <div className="bad">Cannot be applied as proposed: {form.unapplied}. Redo or edit it.</div>}
        {mode === "edit" && inline ? <FormEditor value={text} onChange={setText} onSave={() => void saveEdit()}
            label={`Your text for this unit: removed words in << >>, added words in {{ }}`} />
          : form.elsewhere ? <><p className="muted">The change, in the paragraph it belongs to:</p>
              <Diff before={form.elsewhere.before} after={form.elsewhere.after} viewKey={`authorlm.wf.textView.${manuscript}.${inst}.${unit.label}.elsewhere`} /></>
          : byChanges ? <Changes unit={unit} changes={form.changes || []} />
          : noOriginal ? <p className="devedit-diff"><ins className="add">{form.proposed}</ins></p>
          : <Diff before={unit.before} after={form.proposed} viewKey={`authorlm.wf.textView.${manuscript}.${inst}.${unit.label}`} />}
        <ListenBar before={unit.before} reason={form.reason} after={proposedText(unit.before, form)} manuscript={manuscript} plan={unit.kind === "plan"}
          menuKey={`authorlm.wf.listenMenu.${manuscript}.${inst}.${unit.label}`} />
      </>}
      {!pending && <>
        {unit.state === "open" && kept && <div className="muted wf-where">No beat's plan claimed this paragraph: keep it, cut it or move it.</div>}
        {wOpen && <div className="muted wf-where">{unit.kind === "removed"
          ? "Taken out of the story during construction. Accept keeps it out; Discuss… to bring it back."
          : "Accept changes nothing; Discuss… to change it."}</div>}
        {wOpen && form?.reason && <div className="wf-reason"><b>Reason:</b> {form.reason}</div>}
        {(unit.state === "accepted" || unit.state === "edited") && byChanges ? <Changes unit={unit} changes={changes} />
          : resolved && unit.state !== "passed" && unit.before && unit.text !== unit.before ? <Diff before={unit.before} after={unit.text || ""} viewKey={`authorlm.wf.textView.${manuscript}.${inst}.${unit.label}`} />
          : <p className="devedit-diff">{unit.text || unit.before || <i className="muted">(empty)</i>}</p>}
        {unit.unapplied && <div className="bad">{unit.kind === "elsewhere" ? "Cannot be accepted" : "Not applied"}: {unit.unapplied}</div>}
        {unit.state === "passed" && form?.text && form.text !== parentSaid && <Said className="muted" text={form.text} />}
      </>}
      {unit.kind === "plan" && form?.placement && <div className="wf-placement muted">
        Its new text goes in {whereWords(form.placement)}; the rest of the essay stays.
        {form.placement.supersedes.length > 0 ? <> It takes the place of: {form.placement.supersedes.map(q => `“${q}”`).join("; ")} (each comes to you once the text is in).</> : " It supersedes no old paragraph."}
      </div>}
      {mode === "redo" && <div className="wf-redo">
        {/* The author's own words first: the box is what they use; the
            blurbs (every one ever made in this manuscript) follow, the
            most recent few in sight and the rest behind "More". */}
        <textarea className="devedit-edit" rows={3} value={free} autoFocus aria-label="What to change"
          placeholder="What should change? (in your words)" onChange={e => setFree(e.target.value)} />
        <div className="muted">Or tick what is wrong (most recent first)</div>
        <div className="wf-blurbs">
          {(moreBlurbs ? visible : visible.slice(0, BLURBS_SHOWN)).map(b => (
            <span key={b.text} className={`wf-blurb${b.hidden ? " hidden" : ""}`}>
              <label><input type="checkbox" checked={ticked.includes(b.text)}
                onChange={e => setTicked(t => e.target.checked ? [...t, b.text] : t.filter(x => x !== b.text))} /> {b.text}</label>
              <button className="wf-x" title={b.hidden ? "Show this blurb again" : "Hide this blurb"} aria-label={b.hidden ? `Show ${b.text}` : `Hide ${b.text}`}
                onClick={() => void run("blurb_hide", { text: b.text, hidden: !b.hidden })}>{b.hidden ? "↺" : "×"}</button>
            </span>))}
          {visible.length > BLURBS_SHOWN && <button className="pill" onClick={() => setMoreBlurbs(!moreBlurbs)}>
            {moreBlurbs ? "Fewer" : `More (${visible.length - BLURBS_SHOWN})…`}</button>}
        </div>
        {moreBlurbs && <div className="devedit-actions">
          <input className="wf-input" value={newBlurb} placeholder="a new blurb (two or three words)" onChange={e => setNewBlurb(e.target.value)} />
          <button className="pill" disabled={!newBlurb.trim() || busy} onClick={async () => {
            if (await run("blurb_add", { blurbs: [newBlurb.trim()] })) { setTicked(t => [...t, newBlurb.trim()]); setNewBlurb(""); }
          }}>Add</button>
          <label className="muted"><input type="checkbox" checked={showHidden} onChange={e => setShowHidden(e.target.checked)} /> show hidden</label>
        </div>}
        {fresh.length > 0 && <label className="muted"><input type="checkbox" checked={withTalk} onChange={e => setWithTalk(e.target.checked)} /> with the discussion below ({fresh.length} exchange{fresh.length === 1 ? "" : "s"})</label>}
        <div className="devedit-actions">
          <button className="pill on" disabled={busy || (!ticked.length && !free.trim() && !(withTalk && fresh.length))} onClick={async () => {
            if (await run("act", { label: unit.label, action: "redo", blurbs: ticked, free, with_discussion: withTalk && fresh.length > 0 })) { setMode(""); setTicked([]); setFree(""); }
          }}>{busy ? "Asking…" : "Redo"}</button>
          <button className="pill" onClick={() => setMode("")}>Cancel</button>
        </div>
      </div>}
      {mode === "move" && <div className="wf-edit">
        <div className="devedit-actions">
          <select className="wf-input" value={moveWhere} aria-label="Where to move it" onChange={e => setMoveWhere(e.target.value)}>
            <option value="after">after the paragraph opening…</option><option value="before">before the paragraph opening…</option>
            <option value="start">to the start of the essay</option><option value="end">to the end of the essay</option>
          </select>
          {(moveWhere === "after" || moveWhere === "before") && <input className="wf-input" value={moveQuote} placeholder="its opening words, exactly"
            aria-label="Opening words of the paragraph" onChange={e => setMoveQuote(e.target.value)} />}
        </div>
        <div className="devedit-actions">
          <button className="pill on" disabled={busy || ((moveWhere === "after" || moveWhere === "before") && !moveQuote.trim())} onClick={async () => {
            if (await run("act", { label: unit.label, action: "move", where: moveWhere, quote: moveQuote })) setMode("");
          }}>Move it</button>
          <button className="pill" onClick={() => setMode("")}>Cancel</button>
        </div>
      </div>}
      {mode === "edit" && <div className="wf-edit">
        {!inline && <textarea className="devedit-edit" autoFocus value={text} onChange={e => setText(e.target.value)}
          rows={Math.min(16, Math.max(4, Math.ceil(text.length / 70) + text.split("\n").length))} aria-label="Your text for this unit" />}
        {/* Writing the unit oneself, from nothing: the old text stays in
            sight, struck, and what is typed is the new text. */}
        <div className="devedit-actions"><button className="pill" onClick={() => {
          const was = form?.elsewhere ? form.elsewhere.before : unit.before;
          setText(inline ? toMarked(diffWords(was, "")) : "");
        }}>Write it fresh</button>
          <span className="muted">{inline ? "Strikes the whole original; type your version after it." : "Empties the box for your version."}</span></div>
        <div className="muted">Tags: {tags.map(t => `[${t}: …]`).join(", ")}, or any [note] to the engine at that spot. {bracket
          ? "This text has a [bracket]. Keep it as written, or send it to the engine to answer the brackets (it keeps your text and changes only what they ask)."
          : "No bracket: this is your text, kept as is."}</div>
        <div className="devedit-actions">
          <button className="pill on" disabled={busy || !editText.trim()} onClick={() => void saveEdit(bracket)}>
            {busy ? "…" : "Keep my text"}</button>
          {bracket && <button className="pill" disabled={busy || !editText.trim()} onClick={() => void saveEdit(false)}>
            Send to the engine for the [notes]</button>}
          {/* Reject stays one click away while editing: Cancel only closes the box. */}
          {pending && <button className="pill" disabled={busy} onClick={async () => {
            if (await run("act", { label: unit.label, action: "reject" })) endEdit();
          }} title={noOriginal || newEssay ? "Drop the proposed text" : "Keep the original"}>
            {kept ? "Keep it" : firstKind === "insert" || noOriginal ? "Reject" : "Keep the original"}</button>}
          <button className="pill" onClick={endEdit}>Cancel (close this box)</button>
        </div>
      </div>}
      {!mode && <div className="devedit-actions">
        {/* An open leftover or cover has its own Ask the engine, which
            works this unit: no second button for the same turn. */}
        {work && !(unit.state === "open" && kept) && <button className="pill on" disabled={busy} onClick={work.go}>{busy ? "Asking…" : `Work ${work.label}`}</button>}
        {pending && <>
          <button className="pill on" disabled={busy || !!form?.unapplied || (unit.kind === "elsewhere" && !!unit.unapplied)} onClick={() => void run("act", { label: unit.label, action: "accept" })}>
            {kept && firstKind === "cut" ? "Cut it" : "Accept"}</button>
          <button className="pill" disabled={busy} onClick={() => void run("act", { label: unit.label, action: "reject" })}
            title={noOriginal || newEssay ? "Drop the proposed text" : "Keep the original"}>{kept ? "Keep it" : firstKind === "insert" || noOriginal ? "Reject" : "Keep the original"}</button>
          <button className="pill" disabled={busy} onClick={() => setMode("redo")}>{kept ? "Merge or redo…" : "Redo…"}</button>
          <button className="pill" disabled={busy} onClick={() => {
            // A change filed under this unit but made to another paragraph
            // is edited on that paragraph (workflow_page._elsewhere).
            const was = form?.elsewhere ? form.elsewhere.before : unit.before;
            const plain = form?.elsewhere ? form.elsewhere.after : proposedText(unit.before, form);
            setText(inline ? editMarks(was, plain) : plain); setMode("edit");
          }}>Edit…</button>
        </>}
        {/* The form came from a discussion: the one it replaced is one
            click away, and going back is recorded (workflow_page.restore_form). */}
        {form?.previous && ["pending", "passed", "open"].includes(unit.state) && <button className="pill" disabled={busy}
          title={`Restore the proposal this discussion replaced${form.previous.reason ? ` (${form.previous.reason})` : ""}`}
          onClick={() => void run("act", { label: unit.label, action: "restore" })}>Back to the previous proposal</button>}
        {wOpen && <button className="pill on" disabled={busy} onClick={() => void run("act", { label: unit.label, action: "reject" })}>
          Accept</button>}
        {unit.state === "open" && kept && <>
          <button className="pill on" disabled={busy} onClick={() => void run("act", { label: unit.label, action: "keep" })}>Keep it</button>
          <button className="pill" disabled={busy} onClick={() => void run("propose", { label: unit.label })}>Ask the engine</button>
        </>}
        {canCut && !(pending && kept && firstKind === "cut") && <button className="pill" disabled={busy} onClick={() => void run("act", { label: unit.label, action: "cut" })}
          title="Take this paragraph out yourself">Cut it</button>}
        {canCut && <button className="pill" disabled={busy} onClick={() => setMode("move")} title="Move this paragraph yourself">Move…</button>}
        {resolved && unit.state !== "passed" && <button className="pill" disabled={busy} onClick={() => void run("reopen", { label: unit.label })}>Reopen</button>}
      </div>}
      {/* Talk with the engine about this unit (owner, 2026-11-27: "there is
          no way to interact with the engine as I did here in the chat"). A
          change request comes back as a revised proposal in place of this
          one (owner, 2026-11-28); a question leaves it as it is. */}
      <Discussion items={thread} job={job} busy={busy} run={run}
        mine={j => j.method === "discuss" && j.params?.label === unit.label}
        send={text => run("discuss", { label: unit.label, text })}
        dismiss={() => job && void run("job_dismiss", { job: job.id })}
        draftKey={`authorlm.wf.discuss.${manuscript}.${inst}.${unit.label}`}
        openKey={`authorlm.wf.discussOpen.${manuscript}.${inst}.${unit.label}`}
        placeholder={unit.kind === "plan" ? "Discuss this plan with the engine…" : "Discuss this with the engine…"}>
        {!mode && canRedo && fresh.length > 0 && <div className="devedit-actions">
          <button className="pill" disabled={busy} onClick={() => void run("act", { label: unit.label, action: "redo", blurbs: [], free: "", with_discussion: true })}>
            Redo with this discussion</button>
          <span className="muted">Ask for a change and the engine revises the proposal; a question leaves it as it is.</span>
        </div>}
      </Discussion>
    </div>
  );
}

// ---------------------------------------------------------------- steps

// The author's brief, on every step (owner, 2026-11-26, at the start step:
// "if I have read the recap for sermon 3 and I've read sermon 3 and I have
// some thoughts about what we should take into account, should I be able
// to edit the brief and add things there?"). Edit opens a roomy textarea;
// Save goes to workflow_page `brief` (core.set_brief). Saving is allowed
// while a model turn runs: that turn keeps the brief it started with.
// Promote a principle or ruling to a style law, one at a time (never in
// bulk): the wording is editable, the aspect and guide chosen. The open
// form's draft (wording, aspect, guide) is a personal, unsent edit, so it
// lives in browser storage per manuscript and decision and survives a
// reload; which decision's form is open is part of that draft.
function PromoteCard({ v, run, asking, manuscript }: {
  v: View; run: (m: string, p: Record<string, unknown>) => Promise<boolean>; asking: boolean; manuscript: string;
}) {
  const pr = v.promotions;
  const openKey = `authorlm.wf.promoteOpen.${manuscript}.${v.instance.id}`;
  const draftKey = (id: string) => `authorlm.wf.promoteDraft.${manuscript}.${id}`;
  const [openId, setOpenState] = useState<string>(() => recall(openKey) || "");
  const [draft, setDraftState] = useState<{ statement: string; aspect: string; guide: string } | null>(null);
  useEffect(() => { setOpenState(recall(openKey) || ""); }, [openKey]);
  useEffect(() => {
    if (!openId) { setDraftState(null); return; }
    const d = pr?.decisions.find(x => x.id === openId);
    if (!d || d.law) { setDraftState(null); return; }
    let saved: { statement: string; aspect: string; guide: string } | null = null;
    try { saved = JSON.parse(recall(draftKey(openId)) || "null"); } catch { saved = null; }
    setDraftState(saved || { statement: d.words, aspect: "", guide: pr.root || "" });
  }, [openId, pr]);
  if (!pr || pr.decisions.length === 0) return null;
  const setOpen = (id: string) => { remember(openKey, id); setOpenState(id); };
  const setDraft = (d: { statement: string; aspect: string; guide: string }) => { remember(draftKey(openId), JSON.stringify(d)); setDraftState(d); };
  const close = () => { remember(draftKey(openId), ""); setOpen(""); };
  return (
    <div className="card wf-promote">
      <div className="card-head"><span>Principles and rulings</span></div>
      <p className="muted">Promote the ones you want as style laws, one at a time; the law's notes quote the decision and this instance.</p>
      {pr.decisions.map(d => <div key={d.id} className="wf-promote-row">
        <div><b>{d.kind}</b>: {d.words} <span className="muted">· {new Date(d.created_at).toLocaleDateString([], { dateStyle: "medium" })}{d.reason ? ` · ${d.reason}` : ""}</span></div>
        {d.law ? <div className="muted">{d.law.missing
          ? <>Promoted to law {d.law.id}, which no longer exists (authorlm doctor reports it).</>
          : <>Promoted: <a href={`#${encodeURIComponent(manuscript)}/style:${d.law.guide ? `guide:${encodeURIComponent(d.law.guide)}` : "all"}`}>{d.law.aspect} law {d.law.id}</a>
            {d.law.guide ? ` in ${d.law.guide}` : ""}{d.law.status !== "active" ? ` (${d.law.status})` : ""}: {d.law.statement}</>}</div>
          : openId !== d.id ? <div className="devedit-actions"><button className="pill" onClick={() => setOpen(d.id)}>Promote…</button></div>
          : draft && <>
            <textarea className="devedit-edit" aria-label="The law's wording" rows={Math.max(3, Math.ceil(draft.statement.length / 70))}
              value={draft.statement} onChange={e => setDraft({ ...draft, statement: e.target.value })} />
            <div className="devedit-actions">
              <select aria-label="Aspect" value={draft.aspect} onChange={e => setDraft({ ...draft, aspect: e.target.value })}>
                <option value="">aspect…</option>{pr.aspects.map(a => <option key={a} value={a}>{a}</option>)}</select>
              <select aria-label="Style guide" value={draft.guide} onChange={e => setDraft({ ...draft, guide: e.target.value })}>
                {pr.guides.map(g => <option key={g} value={g}>{g}{g === pr.root ? " (root)" : ""}</option>)}</select>
              <button className="pill on" disabled={asking || !draft.aspect || !draft.statement.trim() || !draft.guide} onClick={async () => {
                if (await run("promote", { decision: d.id, statement: draft.statement, aspect: draft.aspect, guide: draft.guide })) close();
              }}>{asking ? "Promoting…" : "Promote to law"}</button>
              <button className="pill" disabled={asking} onClick={close}>Cancel</button>
            </div></>}
      </div>)}
    </div>
  );
}

// A fold the owner opens or closes; only a choice that differs from the
// default is stored, so a section folds again by default at a later step.
// A default that moves (a change becomes the first one waiting, a
// discussion gets its first message) is followed unless a choice is stored.
function useOpen(key: string, dflt: boolean): [boolean, (b: boolean) => void] {
  const read = () => { const r = recall(key); return r ? r === "1" : dflt; };
  const [open, setOpen] = useState<boolean>(read);
  useEffect(() => { setOpen(read()); }, [key, dflt]);  // eslint-disable-line react-hooks/exhaustive-deps
  return [open, (b: boolean) => { remember(key, b === dflt ? "" : b ? "1" : "0"); setOpen(b); }];
}

function span(us: { label: string }[]): string {
  return us.length === 1 ? us[0].label : `${us[0].label}–${us[us.length - 1].label}`;
}

// A one-line peek with the Markdown marks dropped (a folded line never shows
// raw asterisks).
function plainLine(text: string): string {
  return firstLine((text || "").replace(/\*\*|__|`/g, "").replace(/^\s*(#+|[-*]|\d+\.)\s+/gm, ""));
}

function firstLine(text: string): string {
  const line = (text || "").trim().split("\n")[0];
  return line.length > 120 ? line.slice(0, 117) + "…" : line;
}

function BriefCard({ v, run, asking, manuscript }: {
  v: View; run: (m: string, p: Record<string, unknown>) => Promise<boolean>; asking: boolean; manuscript: string;
}) {
  const inst = v.instance;
  const key = `authorlm.wf.briefDraft.${manuscript}.${inst.id}`;
  const [draft, setDraftState] = useState<string | null>(() => { const d = recall(key); return d ? d : null; });
  const setDraft = (d: string | null) => { remember(key, d ?? ""); setDraftState(d); };
  useEffect(() => { const d = recall(key); setDraftState(d ? d : null); }, [key]);
  const [shown, setShown] = useOpen(`authorlm.wf.briefOpen.${manuscript}.${inst.id}.${inst.step}`, false);
  const open = inst.step !== "done";
  const turnRunning = v.job?.state === "running";
  const changes = v.decisions.filter(d => d.kind === "brief-change");
  const last = changes[changes.length - 1];
  if (!open && !inst.brief) return null;
  const editing = open && draft !== null;
  const unchanged = editing && draft.trim() === (inst.brief || "").trim();
  // Past the start step the brief is read, not worked, so it folds to one
  // line (owner, 2026-11-29: "The letter should be collapsed so that I don't
  // have to scroll through the whole thing, along with any other sections
  // that are not in the present stage"). Opening it is a personal setting
  // and survives a reload: browser storage, per instance and step.
  const due = open ? v.brief_check || "" : "";
  const folds = inst.step !== "start" && !editing && !!inst.brief && !due;
  if (folds && !shown) return (
    <div className="card wf-brief wf-folded">
      <button className="wf-fold" aria-expanded={false} onClick={() => setShown(true)}>
        <span className="wf-fold-title">▸ The brief</span>
        <span className="muted wf-fold-peek">{firstLine(inst.brief)}</span></button>
    </div>);
  return (
    <div className="card wf-brief">
      <div className="card-head">{folds
          ? <button className="wf-fold" aria-expanded={true} onClick={() => setShown(false)}><span className="wf-fold-title">▾ The brief</span></button>
          : <span>The brief</span>}
        {open && !editing && <button className="pill" onClick={() => setDraft(inst.brief || "")}>Edit</button>}</div>
      {due && <div className="bad">The story has changed since this workflow last saw it. Update the brief before the next model turn: does it still point at what needs doing? Rulings already made stay as they are. (Or close the workflow, or start over.)</div>}
      {!editing && (inst.brief ? <p className="wf-brief-text">{inst.brief}</p>
        : <p className="muted">No brief yet: say what to build or improve, and what to take into account.</p>)}
      {!editing && last && <div className="muted">Edited {changes.length > 1 ? `${changes.length} times; last ` : ""}at the {STEP_WORDS[last.detail.step] || last.detail.step} step, {new Date(last.created_at).toLocaleString([], { dateStyle: "medium", timeStyle: "short" })}{v.turns.length ? ". Earlier turns kept the brief they had." : "."}</div>}
      {editing && <>
        <textarea className="devedit-edit wf-brief-edit" autoFocus value={draft} aria-label="The brief"
          rows={Math.min(24, Math.max(8, draft.split("\n").length + Math.ceil(draft.length / 60)))}
          placeholder="What to build or improve, and what to take into account (several paragraphs are fine)"
          // The caret opens at the end: the usual edit is adding thoughts.
          onFocus={e => { const n = e.currentTarget.value.length; e.currentTarget.setSelectionRange(n, n); }}
          onChange={e => setDraft(e.target.value)} />
        <div className="muted">{turnRunning
          ? "A turn is running: it uses the brief it started with; the next turn reads the one you save."
          : "The next model turn reads the brief you save; earlier turns keep the one they had."}</div>
        <div className="devedit-actions">
          <button className="pill on" disabled={asking || unchanged} onClick={async () => {
            if (await run("brief", { brief: draft })) setDraft(null);
          }}>{asking ? "Saving…" : "Save"}</button>
          <button className="pill" disabled={asking} onClick={() => setDraft(null)}>Cancel</button>
        </div>
      </>}
    </div>
  );
}

function StartStep({ v, run, busy, manuscript }: { v: View; run: (m: string, p: Record<string, unknown>) => Promise<boolean>; busy: boolean; manuscript: string }) {
  const inst = v.instance;
  const recs = v.recommendations;
  // Which turn is running: a button is named for its own work only.
  const doing = v.job?.state === "running" ? v.job.method : "";
  // "Asking…" only while this button's own request is out: other actions
  // (On to Letter, a list change) make the page busy too.
  const [asked, setAsked] = useState(false);
  const [emptyOpen, setEmptyOpen] = useOpen(`authorlm.wf.emptyLists.${manuscript}.${inst.id}`, false);
  const listCard = (which: typeof LISTS[number]) => (
      <div className="card" key={which}>
        <div className="card-head"><span>{LIST_WORDS[which]}</span></div>
        {(inst[which] || []).length ? <ul className="wf-list">{(inst[which] || []).map(e => <li key={e}>{short(e)}
          {inst.step !== "done" && <button className="wf-x" aria-label={`Remove ${e}`} disabled={busy}
            onClick={() => void run("list", { list: which, essay: e, change: "remove" })}>×</button>}</li>)}</ul>
          : <p className="muted">None.</p>}
        {inst.step !== "done" && <select value="" disabled={busy} aria-label={`Add to ${which}`}
          onChange={e => { if (e.target.value) void run("list", { list: which, essay: e.target.value, change: "add" }); }}>
          <option value="">Add an essay…</option>
          {/* Sources are drafts under _drafts/; the other lists take essays of the book. */}
          {(which === "sources" ? v.drafts || [] : v.order).filter(e => e !== inst.file && !(inst[which] || []).includes(e)).map(e => <option key={e} value={e}>{which === "sources" ? e.replace(/^_drafts\//, "") : short(e)}</option>)}
        </select>}
      </div>);
  return <>
    {inst.carried_from && <div className="card muted">Choices carried from the last instance.
      {(v.since_last.added.length || v.since_last.removed.length) ? ` Since then: added ${v.since_last.added.join(", ") || "none"}; removed ${v.since_last.removed.join(", ") || "none"}.` : " The reading order has not changed since."}</div>}
    {/* A list the author has not touched folds into one line with the
        other empty ones (owner, 2026-12-11: "parts of the page that I have
        not interacted with … minimized to begin with"); a list with essays
        in it stays open. Picking an essay adds it at once: no second
        button. Opening the folded lists is a personal setting, browser
        storage per instance (`authorlm.wf.emptyLists.<ms>.<instance>`). */}
    {LISTS.filter(which => (inst[which] || []).length).map(listCard)}
    {LISTS.some(which => !(inst[which] || []).length) && <div className="card wf-folded">
      <button className="wf-fold" aria-expanded={emptyOpen} onClick={() => setEmptyOpen(!emptyOpen)}>
        <span className="wf-fold-title"><span aria-hidden="true">{emptyOpen ? "▾" : "▸"}</span> {LISTS.some(which => (inst[which] || []).length) ? "Other lists" : "Lists"}</span>
        <span className="muted wf-fold-peek">{LISTS.filter(which => !(inst[which] || []).length).map(which => LIST_WORDS[which].split(" — ")[0]).join(", ")}: none</span></button></div>}
    {emptyOpen && LISTS.filter(which => !(inst[which] || []).length).map(listCard)}
    <div className="card">
      <div className="card-head"><span>Recommendations</span></div>
      {!recs.asked && <p className="muted">The engine reads the book's summaries as they are stored, and recommends essays for each list, with a reason each; nothing changes without your word.</p>}
      {doing === "summaries" && v.job && <JobProgress job={v.job} />}
      {inst.step === "start" && doing !== "summaries" && v.summaries && (v.summaries.stale.length + v.summaries.missing.length) > 0 && <div className="devedit-actions">
        <span className="muted">Out of date among the {v.summaries.total} {v.summaries.total === 1 ? "summary" : "summaries"} this workflow reads (your Aware list): {[...v.summaries.stale, ...v.summaries.missing].map(short).join(", ")}.</span>
        <button className="pill" disabled={busy} title="Rebuilds only the summaries named here, billed like authorlm summarize rebuild (about two cents an essay)"
          onClick={() => void run("summaries", {})}>{v.summaries.stale.length + v.summaries.missing.length === 1 ? "Bring it up to date" : "Bring them up to date"}</button>
      </div>}
      {recs.text && <p className="muted">{recs.text}</p>}
      {recs.items.map(r => (
        <div key={r.label} className="wf-rec">
          <div><b>{r.change === "remove" ? "Remove" : "Add"} {short(r.essay)}</b> {r.change === "remove" ? "from" : "to"} <i>{r.list}</i>: {r.reason}</div>
          {r.answer ? <span className="state done">{r.answer}</span> : <div className="devedit-actions">
            <button className="pill on" disabled={busy} onClick={() => void run("rec", { list: r.list, essay: r.essay, change: r.change, reason: r.reason, verdict: "accept" })}>Accept</button>
            <button className="pill" disabled={busy} onClick={() => void run("rec", { list: r.list, essay: r.essay, change: r.change, verdict: "decline" })}>Decline</button>
          </div>}
        </div>))}
      {inst.step === "start" && <button className="pill on" disabled={busy} onClick={async () => { setAsked(true); try { await run("recommend", {}); } finally { setAsked(false); } }}>
        {(asked || doing === "recommend") ? "Asking…" : recs.asked ? "Ask again" : "Recommend"}</button>}
    </div>
  </>;
}

// A draft kept in localStorage as JSON (see the header: unsaved letter
// edits survive a reload); null when no edit is open.
function useJsonDraft<T>(key: string): [T | null, (d: T | null) => void] {
  const read = () => { try { const s = recall(key); return s ? JSON.parse(s) as T : null; } catch { return null; } };
  const [draft, setState] = useState<T | null>(read);
  useEffect(() => { setState(read()); }, [key]);  // eslint-disable-line react-hooks/exhaustive-deps
  const set = (d: T | null) => { remember(key, d === null ? "" : JSON.stringify(d)); setState(d); };
  return [draft, set];
}

const rowsFor = (s: string, min = 2) => Math.min(14, Math.max(min, s.split("\n").length + Math.ceil(s.length / 48)));

// The letter's Keep list, editable while the instance is at the letter step
// (owner, 2026-11-26: "the keep section in the letter output cannot be
// edited ... so that I can change it before we move to the next stage").
// Save goes to workflow_page `keep` (core.set_keep): the whole list; the
// letter's own list stays in its text and on the record.
function KeepCard({ L, here, run, busy, asking, manuscript, inst }: {
  L: Letter; here: boolean; run: (m: string, p: Record<string, unknown>) => Promise<boolean>; busy: boolean; asking: boolean; manuscript: string; inst: string;
}) {
  const [draft, setDraft] = useJsonDraft<string[]>(`authorlm.wf.keepDraft.${manuscript}.${inst}`);
  const editing = here && draft !== null;
  if (!editing && !L.keep.length && !here) return null;
  const clean = (draft || []).map(k => k.trim()).filter(Boolean);
  const unchanged = editing && JSON.stringify(clean) === JSON.stringify(L.keep);
  const put = (i: number, s: string) => setDraft((draft || []).map((k, j) => j === i ? s : k));
  return (
    <div className="card wf-keep">
      <div className="card-head"><span>Keep</span>
        {L.keep_edited && <span className="wf-edited">edited</span>}
        {here && !editing && <button className="pill" onClick={() => setDraft(L.keep.length ? [...L.keep] : [""])}>Edit</button>}</div>
      {!editing && (L.keep.length ? <ul>{L.keep.map((k, i) => <li key={i}>{k}</li>)}</ul>
        : <p className="muted">Nothing named to keep.</p>)}
      {!editing && L.keep_edited && <details><summary className="muted">The letter's list</summary>
        <ul className="muted">{L.keep_letter.map((k, i) => <li key={i}>{k}</li>)}</ul></details>}
      {editing && <>
        {draft!.map((k, i) => <div key={i} className="wf-keep-item">
          <textarea className="devedit-edit" rows={rowsFor(k)} value={k} aria-label={`Keep item ${i + 1}`}
            placeholder="What to keep" onChange={e => put(i, e.target.value)} />
          <button className="wf-x" aria-label={`Remove keep item ${i + 1}`} onClick={() => setDraft(draft!.filter((_, j) => j !== i))}>×</button>
        </div>)}
        <button className="pill" onClick={() => setDraft([...draft!, ""])}>+ Add an item</button>
        <div className="muted">Construction and every later turn keep the list you save; the letter's own stays on the record.</div>
        <div className="devedit-actions">
          <button className="pill on" disabled={busy || unchanged} onClick={async () => {
            if (await run("keep", { items: clean })) setDraft(null);
          }}>{asking ? "Saving…" : "Save"}</button>
          <button className="pill" disabled={asking} onClick={() => setDraft(null)}>Cancel</button>
        </div>
      </>}
    </div>
  );
}

const FIELDS = [["title", "Title"], ["where", "Where"], ["what", "What is wrong"], ["why", "Why it matters"], ["direction", "Direction"]] as const;
type FindingDraft = Record<string, string>;

// One finding of the letter, with its verdict buttons and an Edit control
// for small tweaks (owner, 2026-11-26: "if I can edit the recommendation as
// well, that would be ideal. So I can tweak it in minor ways"). Editable
// before and after the verdict while the letter step is open; Save goes to
// workflow_page `finding_edit` (core.edit_finding) with the changed fields.
const VERDICT_WORDS: Record<string, string> = { accept: "accepted", reject: "rejected", defer: "deferred" };
const VERDICT_LABEL: Record<string, string> = { accept: "Accepted", reject: "Rejected", defer: "Deferred" };

function FindingCard({ f, here, run, busy, asking, manuscript, inst, reason, setReason, revised = false }: {
  f: Finding; here: boolean; run: (m: string, p: Record<string, unknown>) => Promise<boolean>; busy: boolean; asking: boolean;
  manuscript: string; inst: string; reason: string; setReason: (s: string) => void; revised?: boolean;
}) {
  const [draft, setDraft] = useJsonDraft<FindingDraft>(`authorlm.wf.findingDraft.${manuscript}.${inst}.${f.item}`);
  const editing = here && draft !== null;
  const [already, setAlready] = useState(false);
  const now: FindingDraft ={ title: f.title, where: f.where, what: f.what, why: f.why, direction: f.direction, tier: f.tier };
  const changed = editing ? Object.fromEntries(Object.entries(draft!).filter(([k, s]) => s.trim() !== (now[k] || ""))) : {};
  return (
    <div className={`card wf-finding${f.verdict ? " ruled" : ""}`} id={`finding-${f.item}`}>
      <div className="card-head"><span>{f.item}</span>{f.tier && <span className={`wf-tier ${f.tier}`}>{f.tier}</span>}
        {f.edited.length > 0 && <span className="wf-edited" title={`You changed: ${f.edited.join(", ")}`}>edited</span>}
        {f.verdict && <span className="state done">{f.verdict}{f.reason ? `: ${f.reason}` : ""}</span>}
        {here && !editing && <button className="pill wf-edit" onClick={() => setDraft(now)}>Edit</button>}</div>
      {!editing && <>
        {f.continues && <p className="muted wf-continues">Continues {f.continues.item} of the earlier letter ({f.continues.title}): {f.continues.verdict
          ? <>you {VERDICT_WORDS[f.continues.verdict] || f.continues.verdict} it{f.continues.reason ? ` — ${f.continues.reason}` : ""}.</> : "not ruled there."}</p>}
        {revised && !f.continues && <p className="muted wf-continues">New in this letter.</p>}
        <p><b>{f.title}</b></p>
        {/* The verdict, unmistakable (owner, 2026-11-26: he pressed Accept on a
            finding already accepted and thought it was "not taking my accept"). */}
        <p className={`wf-verdict ${f.verdict || "open"}`}>{f.verdict
          ? <>{VERDICT_LABEL[f.verdict] || f.verdict} ✓{f.reason ? ` — ${f.reason}` : ""}</> : "Not yet decided"}</p>
        {f.where && <p><span className="muted">Where:</span> {f.where}</p>}
        {f.what && <p><span className="muted">What is wrong:</span> {f.what}</p>}
        {f.why && <p><span className="muted">Why it matters:</span> {f.why}</p>}
        {f.direction && <p><span className="muted">Direction:</span> {f.direction}</p>}
        {!f.what && !f.direction && f.text && <pre className="wf-pre">{f.text}</pre>}
        {f.edited.length > 0 && <details><summary className="muted">The letter's words</summary>
          {f.edited.map(k => <p key={k} className="muted"><span>{(FIELDS.find(x => x[0] === k) || [k, "Tier"])[1]}:</span> {f.original[k] || "—"}</p>)}</details>}
      </>}
      {editing && <div className="wf-finding-edit">
        {FIELDS.map(([k, label]) => <label key={k}><span className="muted">{label}</span>
          <textarea className="devedit-edit" rows={rowsFor(draft![k] || "", k === "title" ? 1 : 2)} value={draft![k] || ""}
            onChange={e => setDraft({ ...draft!, [k]: e.target.value })} /></label>)}
        <label><span className="muted">Tier</span>
          <select value={draft!.tier || ""} onChange={e => setDraft({ ...draft!, tier: e.target.value })}>
            {!draft!.tier && <option value="">(none)</option>}
            {["must", "should", "could"].map(t => <option key={t} value={t}>{t}</option>)}
          </select></label>
        <div className="muted">Construction and every later turn work from your version; the letter's words stay on the record.</div>
        <div className="devedit-actions">
          <button className="pill on" disabled={busy || !Object.keys(changed).length || !(draft!.title || "").trim()} onClick={async () => {
            if (await run("finding_edit", { item: f.item, fields: changed })) setDraft(null);
          }}>{asking ? "Saving…" : "Save"}</button>
          <button className="pill" disabled={asking} onClick={() => setDraft(null)}>Cancel</button>
        </div>
      </div>}
      {here && !editing && <div className="devedit-actions">
        {/* Re-ruling a continued finding is one tap: the earlier verdict and reason. */}
        {!f.verdict && f.continues?.verdict && <button className="pill on wf-again" disabled={busy}
          onClick={() => void run("finding", { item: f.item, verdict: f.continues!.verdict, reason: f.continues!.reason || "" })}>
          {f.continues.verdict[0].toUpperCase() + f.continues.verdict.slice(1)} again</button>}
        <input className="wf-input" placeholder="reason (optional)" value={reason} onChange={e => setReason(e.target.value)} />
        {/* The chosen verdict reads "Accepted ✓" (filled); pressing it again
            sends nothing and says it is already chosen. */}
        {(["accept", "reject", "defer"] as const).map(verdict => {
          const chosen = f.verdict === verdict;
          return <button key={verdict} className={`pill${chosen ? " on wf-chosen" : ""}`} disabled={busy} aria-pressed={chosen}
            onClick={() => { if (chosen) { setAlready(true); return; } setAlready(false); void run("finding", { item: f.item, verdict, reason }); }}>
            {chosen ? `${VERDICT_LABEL[verdict]} ✓` : verdict[0].toUpperCase() + verdict.slice(1)}</button>;
        })}
        {already && f.verdict && <span className="muted wf-already">Already {VERDICT_WORDS[f.verdict]}.</span>}
      </div>}
    </div>
  );
}

// "Revise the letter" with the author's optional note on what to look at
// differently (owner, 2026-11-26: "Even if I accept the findings, it need
// not necessarily cause me to not be able to redraft"). From the letter
// step to the filters; it runs as a background turn (`revise_letter`, a
// job like the others). The unsent note survives a reload (header).
function RevisePanel({ v, run, busy, manuscript }: {
  v: View; run: (m: string, p: Record<string, unknown>) => Promise<boolean>; busy: boolean; manuscript: string;
}) {
  const key = `authorlm.wf.reviseNote.${manuscript}.${v.instance.id}`;
  const [note, setNoteState] = useState<string | null>(() => { const d = recall(key); return d ? d : null; });
  const setNote = (d: string | null) => { remember(key, d ?? ""); setNoteState(d); };
  useEffect(() => { const d = recall(key); setNoteState(d ? d : null); }, [key]);
  const step = v.instance.step;
  if (!v.letter.revise) return null;
  const after = step === "letter" ? "" : step === "filters"
    ? " Its passes re-tick the filter list; units already filtered keep theirs."
    : " Units you accepted stay accepted; the walk goes on from where it is.";
  if (note === null) return <div className="devedit-actions wf-revise">
    <button className="pill" disabled={busy} onClick={() => setNote(" ")}>Revise the letter…</button>
  </div>;
  return <div className="wf-revise">
    <textarea className="devedit-edit" rows={3} value={note.trimStart()} autoFocus aria-label="What to look at differently"
      placeholder="Optional: what to look at differently this time" onChange={e => setNote(e.target.value || " ")} />
    <div className="muted">A new letter on the essay as it now stands replaces this one, which stays on the record.{after}</div>
    <div className="devedit-actions">
      <button className="pill on" disabled={busy} onClick={async () => {
        if (await run("revise_letter", { note: note.trim() })) setNote(null);
      }}>{busy ? "Revising…" : "Revise the letter"}</button>
      <button className="pill" disabled={busy} onClick={() => setNote(null)}>Cancel</button>
    </div>
  </div>;
}

function LetterStep({ v, run, busy, asking, manuscript }: {
  v: View; run: (m: string, p: Record<string, unknown>) => Promise<boolean>; busy: boolean; asking: boolean; manuscript: string;
}) {
  const L = v.letter;
  const [reasons, setReasons] = useState<Record<string, string>>({});
  // The letter in force is ruled, edited and discussed from the letter step
  // to the filters (LETTER_STEPS); it is first written at the letter step.
  const here = LETTER_STEPS.includes(v.instance.step);
  const drafting = v.instance.step === "letter";
  return <>
    {!L.drafted && <div className="card">
      <p className="muted">One reading of the whole essay: numbered findings with a tier each, what to keep, which passes the essay needs, and short paragraph notes.</p>
      {drafting && <div className="devedit-actions">
        <button className="pill on" disabled={busy} onClick={() => void run("letter", {})}>{busy ? "Writing…" : "Write the letter"}</button>
        {v.instance.kind === "new" && <button className="pill" disabled={busy} onClick={() => void run("accept_letter", {})}
          title="A new essay's letter is its beat plan: accept without findings">Accept with no findings</button>}
      </div>}
    </div>}
    {L.drafted && <div className="card">
      {/* When every finding is ruled, say so and point at the next step's
          button (the gate bar at the top of the page). */}
      {L.findings.length > 0 && !L.unruled.length && (v.instance.step === "letter"
        ? <div className="devedit-actions wf-all-decided"><span>All {L.findings.length} findings decided.</span>
            {!v.gate && <button className="pill on" disabled={busy} onClick={() => void run("advance", {})}>On to {STEP_WORDS[v.next_step || ""]}</button>}</div>
        : <p className="wf-all-decided">All {L.findings.length} findings decided — the walk goes on.</p>)}
      {L.revision > 0 && <p className="muted">Revision {L.revision} of the letter, asked at the {STEP_WORDS[L.revised_at] || L.revised_at} step{L.note ? `: “${L.note}”` : ""}. The earlier letter is kept below.</p>}
      {L.unruled.length > 0 && v.instance.step !== "letter" && <p>{L.unruled.length} finding(s) wait for your verdict before the walk goes on.</p>}
      {drafting && !L.findings.length && <div className="devedit-actions"><span className="muted">The letter as written has no findings.</span>
        <button className="pill on" disabled={busy} onClick={() => void run("accept_letter", {})}>Accept with no findings</button></div>}
    </div>}
    {L.findings.map(f => <FindingCard key={f.item} f={f} here={here} run={run} busy={busy} asking={asking}
      manuscript={manuscript} inst={v.instance.id} reason={reasons[f.item] ?? ""} revised={L.revision > 0}
      setReason={s => setReasons(r => ({ ...r, [f.item]: s }))} />)}
    {L.drafted && <KeepCard L={L} here={here} run={run} busy={busy} asking={asking} manuscript={manuscript} inst={v.instance.id} />}
    {/* Read once at most, ruled nowhere: one line each until opened. */}
    {L.drafted && <div className="card">
      {Object.keys(L.passes).length > 0 && <details><summary className="muted">Passes the letter asks for: {Object.entries(L.passes).filter(([, p]) => p.needed).map(([n]) => n).join(", ") || "none"}</summary>
        <ul>{Object.entries(L.passes).map(([name, p]) => <li key={name}><b>{name}</b>: {p.needed ? "needed" : "not needed"}{p.reason ? ` — ${p.reason}` : ""}</li>)}</ul></details>}
      {L.notes.length > 0 && <details><summary className="muted">{L.notes.length} paragraph note(s): construction picks each up at its paragraph</summary>
        <ul>{L.notes.map((n, i) => <li key={i}>{n}</li>)}</ul></details>}
      <details><summary className="muted">The letter as written</summary><pre className="wf-pre">{L.text}</pre></details>
      <RevisePanel v={v} run={run} busy={busy} manuscript={manuscript} />
    </div>}
    {L.earlier.length > 0 && <details className="card wf-earlier">
      <summary className="muted">{L.earlier.length} earlier letter(s), superseded: kept on the record, no longer in force</summary>
      {[...L.earlier].reverse().map(e => <div key={e.revision} className="wf-turn">
        <p className="muted">Replaced at the {STEP_WORDS[e.step] || e.step} step{e.note ? `: “${e.note}”` : ""}</p>
        <ul>{e.findings.map(f => <li key={f.item}><b>{f.item}</b>{f.tier ? ` (${f.tier})` : ""}: {f.title} — {f.verdict ? VERDICT_WORDS[f.verdict] || f.verdict : "not ruled"}{f.reason ? `: ${f.reason}` : ""}</li>)}</ul>
      </div>)}
    </details>}
    {(L.drafted || L.discussion.length > 0) && <div className="card">
      <div className="card-head"><span>Discussion</span></div>
      {here ? <Discussion items={L.discussion} job={v.job} busy={busy} run={run}
        mine={j => j.method === "letter_reply"}
        send={text => run("letter_reply", { text })}
        dismiss={() => v.job && void run("job_dismiss", { job: v.job.id })}
        draftKey={`authorlm.wf.discuss.${manuscript}.${v.instance.id}.letter`}
        placeholder="Debate a finding, ask a question…" />
        : L.discussion.map(d => <div key={d.seq} className="wf-turn">
          {d.author && <p><b>You:</b> {d.author}</p>}{d.reply && <p className="wf-said"><b>Editor:</b> {d.reply}</p>}</div>)}
    </div>}
  </>;
}

// The letter in force, above the walk at construction, the wrap-up and the
// filters: its findings waiting for a verdict (the walk waits for them), a
// way to the Letter step to rule them, and Revise the letter.
function LetterInForce({ v, run, busy, manuscript, toLetter }: {
  v: View; run: (m: string, p: Record<string, unknown>) => Promise<boolean>; busy: boolean; manuscript: string; toLetter: () => void;
}) {
  const L = v.letter;
  if (!L.drafted) return null;
  const ruled = L.findings.filter(f => f.verdict).length;
  return <div className="card wf-in-force">
    <div className="card-head"><span>The letter in force</span>
      <span className="muted">{L.revision ? `revision ${L.revision} · ` : ""}{L.findings.length} finding(s), {ruled} ruled</span></div>
    {L.unruled.length > 0 && <div className="devedit-actions">
      <span>{L.unruled.length} new finding(s) wait for your verdict; the walk goes on once they are ruled.</span>
      <button className="pill on" onClick={toLetter}>Rule them at the Letter step</button>
    </div>}
    <RevisePanel v={v} run={run} busy={busy} manuscript={manuscript} />
  </div>;
}

// A walk unit's card, folded to one line unless it wants the owner's action
// (`expanded`). Opening a folded one is a personal setting kept in browser
// storage (`authorlm.wf.unitOpen.<ms>.<instance>.<step>.<label>`), so it
// survives a reload; the value is the unit's state when it was opened, so
// once the unit's state changes the card folds again by default.
function WalkCard({ unit, expanded, openKey, children }: { unit: Unit; expanded: boolean; openKey: string; children: ReactNode }) {
  const [openAt, setOpenAt] = useState(() => recall(openKey));
  useEffect(() => { setOpenAt(recall(openKey)); }, [openKey]);
  if (expanded) return <>{children}</>;
  const open = openAt === unit.state;
  const set = (b: boolean) => { const at = b ? unit.state : ""; remember(openKey, at); setOpenAt(at); };
  const done = ["accepted", "rejected", "dropped", "edited", "passed"].includes(unit.state);
  const peek = plainLine(unit.text ?? unit.before ?? "");
  return <>
    <div className="card wf-folded wf-unit-line" id={open ? undefined : `unit-${unit.label}`}>
      <button className="wf-fold" aria-expanded={open} onClick={() => set(!open)}>
        <span className="wf-fold-title"><span aria-hidden="true">{open ? "▾" : "▸"}</span> {unit.label}</span>
        <span className={`state${done ? " done" : ""}`}>{unit.skipped ? `skipped: ${unit.skipped}` : STATE_WORDS[unit.state] || unit.state}</span>
        {!open && peek && <span className="muted wf-fold-peek wf-line-peek">{peek}</span>}</button></div>
    {open && children}
  </>;
}

function WalkStep({ v, run, busy, manuscript, showHidden, setShowHidden }: {
  v: View; run: (m: string, p: Record<string, unknown>) => Promise<boolean>; busy: boolean; manuscript: string;
  showHidden: boolean; setShowHidden: (b: boolean) => void;
}) {
  const w = v.walk!;
  const inst = v.instance;
  const newEssay = inst.kind === "new";
  const all = w.units;
  // The filters show one section at a time (owner, 2026-11-28: "Only show
  // the section being processed at the time"): the pending unit, or a split
  // with pending changes and those changes. Ruled and unworked sections are
  // not shown. After a ruling the next section is asked for at once ("Once I
  // accept a section edits on the page, we should automatically do the next
  // one"); only a ruling made on this page triggers it, never a page load.
  const oneAtATime = inst.step === "filters" && w.mode !== "beats";
  const pendingNow = all.some(u => u.state === "pending");
  const stateOf = (l: string) => all.find(x => x.label === l)?.state;
  const units = oneAtATime
    ? all.filter(u => u.state === "pending"
        || (u.state === "split" && (u.children || []).some(c => stateOf(c) === "pending")))
    : all;
  // Construction shows the paragraph being worked; the ruled paragraphs
  // before it and the unworked ones after it fold into two lines (owner,
  // 2026-11-29, as for the brief above). Beats keep their own layout.
  const focus = inst.step === "construction" && w.mode !== "beats" && !oneAtATime;
  const isNow = (u: Unit) => u.state === "pending"
    || (u.state === "split" && (u.children || []).some(c => stateOf(c) === "pending"))
    || (!!u.parent && stateOf(u.parent) === "split" && u.state === "pending");
  let lo = all.findIndex(isNow), hi = lo;
  if (lo >= 0) { for (let i = all.length - 1; i >= lo; i--) if (isNow(all[i])) { hi = i; break; } }
  else { lo = all.findIndex(u => u.label === w.next); hi = lo; }
  if (lo < 0) { lo = all.length; hi = all.length - 1; }
  const before = focus ? all.slice(0, lo) : [];
  const now = focus ? all.slice(lo, hi + 1) : units;
  const after = focus ? all.slice(hi + 1) : [];
  const [showBefore, setShowBefore] = useOpen(`authorlm.wf.walkBefore.${manuscript}.${inst.id}.${inst.step}`, false);
  const [showAfter, setShowAfter] = useOpen(`authorlm.wf.walkAfter.${manuscript}.${inst.id}.${inst.step}`, false);
  // "Work pN" goes on the next unworked unit's own card when that card is
  // in sight (the current position); otherwise on a card of its own there.
  const noPending = !units.some(u => u.state === "pending");
  const canWork = !!w.next && noPending;
  const workOnCard = canWork && now.some(u => u.label === w.next);
  const work = { label: w.next || "", go: () => void run("propose", {}) };
  // Only the cards that want the owner's action now stay open (owner:
  // "the only card that should be open is one that requires my action right
  // now, and the other card should be collapsed"): a unit waiting for a
  // ruling, a split paragraph while some of its changes wait, the next
  // unworked unit when nothing waits (it carries Work pN), and in the
  // beats walk an open unit (each has its own Keep, Cut or Ask). Every
  // other unit is a one-line summary that opens the full card.
  const needsAction = (u: Unit) => u.state === "pending"
    || (u.state === "split" && (u.children || []).some(c => stateOf(c) === "pending"))
    || (canWork && u.label === w.next)
    || (w.mode === "beats" && u.state === "open");
  // The first change of a split paragraph still waiting for the owner.
  const firstWaiting = (parent: string) => (all.find(x => x.label === parent)?.children || []).find(c => stateOf(c) === "pending");
  const unitForm = (u: Unit) => <WalkCard key={u.label} unit={u} expanded={needsAction(u)}
    openKey={`authorlm.wf.unitOpen.${manuscript}.${inst.id}.${inst.step}.${u.label}`}>
    <UnitForm unit={u} newEssay={newEssay} blurbs={v.blurbs} tags={v.supported_tags}
      manuscript={manuscript} busy={busy} run={runWalk} showHidden={showHidden} setShowHidden={setShowHidden} job={v.job} inst={inst.id}
      parentSaid={u.parent ? all.find(x => x.label === u.parent)?.form?.text || "" : ""}
      reasonFull={!u.parent || firstWaiting(u.parent) === u.label}
      work={workOnCard && u.label === w.next ? work : undefined} /></WalkCard>;
  const tops = all.filter(u => !u.parent);
  const ruledTops = tops.filter(u => u.state !== "open" && u.state !== "pending"
    && !(u.state === "split" && (u.children || []).some(c => stateOf(c) === "pending"))).length;
  const working = v.job?.state === "running";
  // After a ruling the next unit comes on its own, drafted ahead by the
  // server (workflow_page.draft_ahead), at the filters and in construction.
  const autoWalk = (inst.step === "filters" || inst.step === "construction") && w.mode !== "beats";
  const autoNext = useRef(false);
  const runWalk = async (m: string, p: Record<string, unknown>) => {
    const ok = await run(m, p);
    if (ok && autoWalk && m === "act" && ["accept", "reject", "edit", "keep", "cut"].includes(String(p.action)))
      autoNext.current = true;
    return ok;
  };
  useEffect(() => {
    if (!autoWalk || !autoNext.current || busy || working || pendingNow || !w.next) return;
    autoNext.current = false;
    void run("propose", {});
  }, [autoWalk, busy, working, pendingNow, w.next, run]);
  // How the walk goes, in one line, with the progress under it: one card
  // instead of two above the unit being worked.
  const intro = <>
      {w.mode === "beats" ? `Beat by beat: each beat's plan, then its new text ${inst.unit === "section" ? "whole" : "paragraph by paragraph"}, inserted; the old text stays until you rule what each beat supersedes.`
        : `${inst.step === "filters" ? "The filters" : "The accepted findings"}, ${w.unit} by ${w.unit}.`}
      {w.fallback && ` The essay has no subheadings, so it goes by paragraph.`}
      {inst.step === "construction" && v.letter.notes.length > 0 && ` ${v.letter.notes.length} paragraph note(s) from the letter.`}
  </>;
  return <>
    {!autoWalk && <div className="card muted">{intro}</div>}
    {w.earlier.length > 0 && <details className="card">
      <summary className="muted">{w.earlier.length} unit(s) ruled before the last switch of unit or mode: their text is carried into this walk</summary>
      <ul>{w.earlier.map(e => <li key={`${e.stretch}-${e.label}`}><b>{e.label}</b> ({STATE_WORDS[e.state] || e.state}): {e.text || <i className="muted">(empty)</i>}</li>)}</ul>
    </details>}
    {(w.reopen || []).length > 0 && <div className="card wf-reopen">
      <div className="card-head"><span>The revised letter touches units you accepted</span></div>
      <p className="muted">Reopen one to work it again under the new letter; the rest of the walk stays as it is.</p>
      {w.reopen!.map(r => <div key={r.label} className="wf-rec">
        <div><b>{r.finding}</b> ({r.title}) quotes <b>{r.label}</b>: “{r.quote}”</div>
        <div className="devedit-actions">
          <button className="pill on" disabled={busy} onClick={() => void run("reopen", { label: r.label })}>Reopen {r.label}</button>
          <button className="pill" disabled={busy} onClick={() => void run("reopen_decline", { label: r.label })}>Leave {r.label} as accepted</button>
        </div>
      </div>)}
    </div>}
    {inst.step === "filters" && (v.unplaced || []).length > 0 && <div className="card muted">
      Accepted at the wrap-up but not found in the essay, so not placed: {(v.unplaced || []).map(u => `${u.label} (“${u.text}”)`).join("; ")}.</div>}
    {autoWalk && <div className="card muted wf-progress" role="status">
      <div className="wf-progress-count"><b>{ruledTops} of {tops.length}</b> {w.unit}s ruled.</div>
      <div className="wf-progress-bar" aria-hidden="true"><span style={{ width: `${tops.length ? Math.round(100 * ruledTops / tops.length) : 0}%` }} /></div>
      {working && <> <b>Working {w.next || "the next " + w.unit}…</b></>}
      {!working && pendingNow && v.ahead && <> {v.ahead.label} {v.ahead.state === "ready" ? "is drafted and shows as soon as you rule." : "is being drafted meanwhile."}</>}
      <div className="wf-progress-how">{intro}</div></div>}
    {before.length > 0 && <div className="card wf-folded">
      <button className="wf-fold" aria-expanded={showBefore} onClick={() => setShowBefore(!showBefore)}>
        <span className="wf-fold-title"><span aria-hidden="true">{showBefore ? "▾" : "▸"}</span> {before.length} {w.unit}(s) {lo >= all.length ? "worked" : "before this one"}</span>
        <span className="muted wf-fold-peek">{span(before)}</span></button></div>}
    {showBefore && before.map(unitForm)}
    {now.map(unitForm)}
    {/* What moves the walk on, in the current position: "Work pN" when its
        unit's card is not in sight, the beat buttons, the end of the walk. */}
    {((canWork && !workOnCard) || w.end || (w.mode === "beats" && !w.concluded)) && <div className="card devedit-actions wf-walk-next">
      {canWork && !workOnCard &&
        <button className="pill on" disabled={busy} onClick={work.go}>{busy ? "Asking…" : `Work ${w.next}`}</button>}
      {w.mode === "beats" && w.beat_open && noPending &&
        <button className="pill" disabled={busy} onClick={() => void run("beat_done", {})}>Beat {w.beat} done — next beat</button>}
      {w.mode === "beats" && !w.concluded && inst.step === "construction" && noPending &&
        <button className="pill" disabled={busy} onClick={() => void run("conclude", {})}
          title="Construction ends when you conclude it (Q18)">{!w.cover_asked && (w.unclaimed || []).length > 0
            ? `The essay is built — review the ${(w.unclaimed || []).length} old paragraph(s) no beat claimed`
            : "The essay is built — conclude the beats"}</button>}
      {w.end && <span className="muted">{w.mode === "beats" ? "The beats are concluded." : "The walk has reached the end of the essay."}</span>}
      {w.end && !v.gate && <button className="pill on" disabled={busy} onClick={() => void run("advance", {})}>On to {STEP_WORDS[v.next_step || ""]}</button>}
    </div>}
    {after.length > 0 && <div className="card wf-folded">
      <button className="wf-fold" aria-expanded={showAfter} onClick={() => setShowAfter(!showAfter)}>
        <span className="wf-fold-title"><span aria-hidden="true">{showAfter ? "▾" : "▸"}</span> {after.length} {w.unit}(s) not yet worked</span>
        <span className="muted wf-fold-peek">{span(after)}</span></button></div>}
    {showAfter && after.map(unitForm)}
  </>;
}

function WrapupStep({ v, run, busy, manuscript, showHidden, setShowHidden }: {
  v: View; run: (m: string, p: Record<string, unknown>) => Promise<boolean>; busy: boolean; manuscript: string;
  showHidden: boolean; setShowHidden: (b: boolean) => void;
}) {
  const w = v.wrapup!;
  const ticked = new Set(v.principles.map(p => p.words));
  return <>
    {!w.drafted && <div className="card"><p className="muted">The removed passages, the placeholders left, the terms to check, and the principles you stated during the walk.</p>
      <button className="pill on" disabled={busy} onClick={() => void run("wrapup", {})}>{busy ? "Asking…" : "Show the wrap-up"}</button></div>}
    {w.text && <div className="card"><Said text={w.text} /></div>}
    {w.items.map(u => <UnitForm key={u.label} unit={u} newEssay={false} blurbs={v.blurbs} tags={v.supported_tags}
      manuscript={manuscript} busy={busy} run={run} showHidden={showHidden} setShowHidden={setShowHidden} job={v.job} inst={v.instance.id} />)}
    {w.principles.length > 0 && <div className="card">
      <div className="card-head"><span>Principles stated during the walk</span></div>
      <p className="muted">Tick one to make it a candidate style rule (a rule only if accepted later).</p>
      {w.principles.map(p => <div key={p.words} className="devedit-actions">
        <label><input type="checkbox" checked={ticked.has(p.words)} disabled={busy || ticked.has(p.words)}
          onChange={() => void run("principle", { words: p.words, scope: p.scope })} /> {p.words}</label>
        <span className="muted">scope: {p.scope || "not said"}</span></div>)}
    </div>}
  </>;
}

function Checklist({ v, run, busy }: { v: View; run: (m: string, p: Record<string, unknown>) => Promise<boolean>; busy: boolean }) {
  const c = v.checklist!;
  const [ticks, setTicks] = useState<Record<string, boolean>>(() => Object.fromEntries(c.passes.map(p => [p.name, p.ticked])));
  useEffect(() => setTicks(Object.fromEntries(c.passes.map(p => [p.name, p.ticked]))), [c]);
  const here = v.instance.step === "filters";
  const [changing, setChanging] = useState(false);
  if (c.confirmed && !changing && !c.revised_here) return <div className="card wf-checklist wf-folded devedit-actions">
    <span><b>{v.instance.filters.length} filter passes chosen:</b> <span className="muted">{v.instance.filters.join(", ")}</span></span>
    {here && <button className="pill" disabled={busy} onClick={() => setChanging(true)}>Change</button>}</div>;
  return <div className="card wf-checklist">
    <div className="card-head"><span>Filter passes</span>{c.confirmed && <span className="state done">chosen</span>}</div>
    <p className="muted">Ticking only includes a pass; they always run in this order. This manuscript's own filters run after the claim passes and before the line and copy passes.</p>
    {c.revised_here && <p className="wf-revised-line">The letter was revised here: its passes re-tick this list, and the passes you choose now apply only to the units still ahead.</p>}
    {c.passes.map(p => <div key={p.name} className="wf-check">
      <label><input type="checkbox" checked={!!ticks[p.name]} disabled={!here || busy}
        onChange={e => setTicks(t => ({ ...t, [p.name]: e.target.checked }))} /> <b>{p.name}</b></label>
      <span className="muted">{p.stage === "manuscript" && p.summary ? `${p.summary} (${p.why})` : p.why}</span></div>)}
    {here && <button className="pill on" disabled={busy} onClick={async () => { if (await run("filters", { names: c.passes.filter(p => ticks[p.name]).map(p => p.name) })) setChanging(false); }}>
      {c.confirmed ? "Change the selection" : "Use these passes"}</button>}
  </div>;
}

// "Start over from here" (owner, 2026-11-26: "abandoning the workflow
// instance... copying the selections of voice and reference and
// everything that's already there and starting from scratch, but then
// changing the brief as you want it and regenerating the letter"). One
// sentence of reason and the brief (the instance's, editable); the server
// closes this instance as abandoned and starts the new one (core.restart).
function RestartForm({ v, transport, manuscript, onStarted, busy }: {
  v: View; transport: Transport; manuscript: string; busy: boolean; onStarted: (id: string) => Promise<void>;
}) {
  const inst = v.instance;
  const [draft, setDraft] = useJsonDraft<{ reason: string; brief: string }>(`authorlm.wf.restartDraft.${manuscript}.${inst.id}`);
  const [error, setError] = useState("");
  const [sending, setSending] = useState(false);
  if (!draft) return <div className="devedit-actions">
    <button className="pill" disabled={busy} onClick={() => setDraft({ reason: "", brief: inst.brief || "" })}>Start over from here…</button>
  </div>;
  return <div className="wf-restart">
    <div className="muted">Closes {inst.kind} #{inst.number} as abandoned (kept on the record; nothing more lands) and starts #{inst.number + 1} with the same lists, engine, units, filters and this brief. Its letter can read this one's.</div>
    <input className="wf-input wide" placeholder="one sentence: why start over" value={draft.reason}
      onChange={e => setDraft({ ...draft, reason: e.target.value })} aria-label="Why start over" />
    <textarea className="devedit-edit" rows={rowsFor(draft.brief, 4)} value={draft.brief} aria-label="The new instance's brief"
      placeholder="The brief for the new instance" onChange={e => setDraft({ ...draft, brief: e.target.value })} />
    {error && <div className="bad">{error}</div>}
    <div className="devedit-actions">
      <button className="pill on" disabled={busy || sending || !draft.reason.trim()} onClick={async () => {
        setSending(true);
        try {
          const r = await transport.request<{ id: string }>("restart", { id: inst.id, reason: draft.reason, brief: draft.brief });
          setDraft(null); setError(""); await onStarted(r.id);
        } catch (err) { setError((err as Error).message); } finally { setSending(false); }
      }}>{sending ? "Starting…" : "Start over"}</button>
      <button className="pill" disabled={sending} onClick={() => setDraft(null)}>Cancel</button>
    </div>
  </div>;
}

// ------------------------------------------------------------------ jobs

const JOB_WORDS: Record<string, string> = {
  recommend: "Recommending", letter: "Writing the letter", letter_reply: "Answering",
  propose: "Proposing", act: "Redoing", reopen: "Reopening", wrapup: "Writing the wrap-up", discuss: "Answering",
  summaries: "Bringing summaries up to date", revise_letter: "Revising the letter",
};
const clock = (s: number) => `${Math.floor(s / 60)}:${String(Math.floor(s % 60)).padStart(2, "0")}`;

// A running turn: its elapsed time (ticking here between polls) and, when
// it goes essay by essay, a bar with how many are finished, the one it is on
// and about how long is left; else what it has read so far. Shown by JobCard
// and again beside the button that started it, which can be a screen away.
function JobProgress({ job }: { job: Job }) {
  const elapsed = useElapsed(job);
  const p = job.progress || {};
  const done = p.done || 0, total = p.total || 0;
  // One finished essay says too little: they differ a lot in length.
  const left = done >= 2 && done < total ? Math.max(1, Math.round(elapsed / done * (total - done) / 60)) : 0;
  return <div role="status">
    <div><span>{JOB_WORDS[job.method] || job.method}… {clock(elapsed)}</span>
      {total ? <span className="muted"> · {done} of {total} essays done{p.last ? ` · now ${short(p.last)}` : ""}{left ? ` · about ${left} min left` : ""}</span>
        : p.requests ? <span className="muted"> · {p.requests} read request{p.requests === 1 ? "" : "s"} so far{p.last ? ` (last: ${p.last})` : ""}</span> : null}</div>
    {total > 0 && <div className="wf-progress-bar" aria-hidden="true"><span style={{ width: `${Math.round(100 * done / total)}%` }} /></div>}
    <div className="muted">It runs on the server: you may leave this page and come back.</div>
  </div>;
}

// The running turn, or the failed attempt with its error and Retry.
function JobCard({ job, run, dismiss }: { job: Job; run: (m: string, p: Record<string, unknown>) => Promise<boolean>; dismiss: () => void }) {
  const elapsed = job.elapsed;
  const what = JOB_WORDS[job.method] || job.method;
  if (job.state === "running") return <div className="card wf-job"><JobProgress job={job} /></div>;
  return <div className="card wf-job">
    <div className="bad">{what} failed after {clock(elapsed)}: {job.error}</div>
    <div className="muted">Nothing was recorded from this attempt.</div>
    <div className="devedit-actions">
      <button className="pill on" onClick={() => void run(job.method, job.params)}>Retry</button>
      <button className="pill" onClick={dismiss}>Dismiss</button>
    </div>
  </div>;
}

// --------------------------------------------------------------- the page

// The lint step: the Filters page's Lint view over this essay alone (its
// findings in place, its fixes into the file and the Doc, Legitimate use,
// accepting a word), and the instance's own record of the last run, which
// the gate wants. Each run the author makes in the view is recorded on the
// instance (workflow `lint`), so the record and the view read the same file.
function LintStep({ v, transport, lintTransport, manuscript, reload }: {
  v: View; transport: Transport; lintTransport: Transport; manuscript: string; reload: () => Promise<void>;
}) {
  const file = v.instance.file;
  const key = `authorlm.wf.lintFilter.${manuscript}.${file}`;
  const [filter, setFilterState] = useState(() => recall(key));
  const setFilter = (f: string) => { remember(key, f); setFilterState(f); };
  const rec = v.lint ?? null;
  const [err, setErr] = useState("");
  const record = useCallback(async () => {
    try { await transport.request("lint", { id: v.instance.id }); setErr(""); await reload(); }
    catch (e) { setErr((e as Error).message); }
  }, [transport, v.instance.id, reload]);
  const waiting = (v.landing?.waiting || 0) + (v.landing?.needs_owner?.length || 0);
  return <div className="card wf-lint">
    {v.checklist && <p className="muted">Passes run: {v.instance.filters.join(", ") || "none"}.</p>}
    {waiting > 0 && <p className="moved bad-note">{waiting} ruled unit(s) have not landed in the file yet. The instance's lint record reads the essay with them applied; the Lint view below reads the file, where its fixes go. Land them first for the two to agree.</p>}
    {err && <div className="status bad">{err}</div>}
    <p className="muted">{rec ? <>Recorded on this instance{rec.at ? ` (${new Date(rec.at).toLocaleString()})` : ""}: {rec.total ? `${rec.total} finding(s), ${Object.entries(rec.counts).map(([k, n]) => `${n} ${k}`).join(", ")}` : "clean"}
      {rec.source === "file" ? ", from the file" : rec.source === "working" ? ", from the essay with this instance's rulings applied" : ""}
      {rec.ignored ? `; ${rec.ignored} marked legitimate left out` : ""}. The step is done; Advance when you are.</>
      : "Run lint below; the run is recorded on this instance, which is what the step waits for."}</p>
    <Lint transport={lintTransport} manuscript={manuscript} tabs={[]} ticked={[file]} setTicked={() => undefined}
      filter={filter} onFilter={setFilter} scope={file} onRun={record} />
  </div>;
}

export function Workflows({ transport, lintTransport, manuscript, route, onRoute }: {
  transport: Transport; lintTransport: Transport; manuscript: string; route: WorkflowRoute; onRoute: (r: WorkflowRoute) => void;
}) {
  const [ovAll, setOv] = useState<Overview | null>(null);
  // Archived instances (ended for good; core.archive) stay out of the
  // drop-downs unless "Show archived" is ticked: a personal setting, kept in
  // browser storage per manuscript (`authorlm.wf.showArchived.<ms>`). The
  // instance named in the URL is always kept, so a link to one still opens.
  const [showArchived, setShowArchived] = useOpen(`authorlm.wf.showArchived.${manuscript}`, false);
  const ov = useMemo(() => !ovAll || showArchived ? ovAll : {
    ...ovAll, essays: ovAll.essays.map(e => ({ ...e, instances: e.instances.filter(i => !i.archived || i.id === route.instance) })),
  }, [ovAll, showArchived, route.instance]);
  const archivedCount = ovAll ? ovAll.essays.reduce((n, e) => n + e.instances.filter(i => i.archived).length, 0) : 0;
  const [view, setView] = useState<View | null>(null);
  const [error, setError] = useState("");
  const [asking, setBusy] = useState(false);
  // Which request is out (the top button says what moving on is doing).
  const [doing, setDoing] = useState("");
  // Busy while a request is out, or while a model turn runs on the server.
  const busy = asking || view?.job?.state === "running";
  const [showHidden, setShowHiddenState] = useState(() => recall(`authorlm.wf.hiddenBlurbs.${manuscript}`) === "1");
  const setShowHidden = (b: boolean) => { remember(`authorlm.wf.hiddenBlurbs.${manuscript}`, b ? "1" : ""); setShowHiddenState(b); };
  const [startForm, setStartForm] = useState({ kind: "refine", brief: "", engine: "", model: "" });
  const [sw, setSw] = useState({ engine: "", model: "", reason: "", unit: "", mode: "", unitReason: "", skipReason: "", skipTo: "" });

  const loadOv = useCallback(() => transport.request<Overview>("overview", {}).then(o => { setOv(o); setError(""); })
    .catch(err => setError((err as Error).message)), [transport]);
  useEffect(() => { void loadOv(); }, [loadOv]);

  // The essay's instance to show: the one in the URL, else its open one,
  // else its latest.
  const essay = ov?.essays.find(e => e.file === route.essay) || null;
  const instanceId = route.instance || essay?.open || essay?.instances[essay.instances.length - 1]?.id || "";
  const loadView = useCallback(async () => {
    if (!instanceId) { setView(null); return; }
    try { setView(await transport.request<View>("instance", { id: instanceId })); setError(""); }
    catch (err) { setError((err as Error).message); }
  }, [transport, instanceId]);
  useEffect(() => { void loadView(); }, [loadView]);

  // While a model turn runs on the server, poll the instance; the job's
  // end brings the turn (or its error) onto the page.
  const jobRunning = view?.job?.state === "running";
  useEffect(() => {
    if (!jobRunning) return;
    const t = window.setInterval(() => { void loadView(); }, 2000);
    return () => { window.clearInterval(t); void loadOv(); };
  }, [jobRunning, loadView, loadOv]);
  // A model turn that ends while the author waits pings them (ping.ts):
  // seen as the instance's running job giving way to a done or failed one.
  const lastJob = useRef<{ id: string; instance: string } | null>(null);
  useEffect(() => {
    const job = view?.job;
    const inst = view?.instance.id || "";
    const was = lastJob.current;
    if (job?.state === "running") { lastJob.current = { id: job.id, instance: inst }; return; }
    lastJob.current = null;
    if (was && was.instance === inst)
      ping(job?.id !== was.id || job?.state !== "failed",
           `${(view?.instance.file || "").replace(/\.md$/, "")}: ${job?.method || "the turn"} ${job?.state === "failed" ? "stopped" : "is ready"}`);
  }, [view]);
  // The next unit drafted ahead counts as a turn too: when it becomes
  // ready while nothing waits for the author, they are waiting on it, so
  // it pings (owner: "I often have to wait while the next paragraph is
  // being processed").
  const lastAhead = useRef<{ id: string; instance: string } | null>(null);
  useEffect(() => {
    const a = view?.ahead;
    const inst = view?.instance.id || "";
    const was = lastAhead.current;
    if (a?.state === "drafting") { lastAhead.current = { id: a.id, instance: inst }; return; }
    lastAhead.current = null;
    const waitingOnIt = !(view?.walk?.units || []).some(u => u.state === "pending");
    if (was && was.instance === inst && a?.state === "ready" && a.id === was.id && waitingOnIt)
      ping(true, `${(view?.instance.file || "").replace(/\.md$/, "")}: ${a.label} is ready`);
  }, [view]);
  // While the next filter section is drafted ahead, look now and then, so
  // the progress line says when it is ready.
  const drafting = !jobRunning && view?.ahead?.state === "drafting";
  useEffect(() => {
    if (!drafting) return;
    const t = window.setInterval(() => { void loadView(); }, 3000);
    return () => window.clearInterval(t);
  }, [drafting, loadView]);

  // Back to the place on the page once the instance is there; then keep it.
  const restored = useRef("");
  useEffect(() => {
    if (!view || restored.current === view.instance.id) return;
    restored.current = view.instance.id;
    const y = Number(recall(`authorlm.wf.scroll.${manuscript}.${view.instance.id}`) || 0);
    if (y) window.scrollTo({ top: y });
  }, [view, manuscript]);
  useEffect(() => {
    if (!view) return;
    const id = view.instance.id;
    let t = 0;
    const on = () => { window.clearTimeout(t); t = window.setTimeout(() => remember(`authorlm.wf.scroll.${manuscript}.${id}`, String(Math.round(window.scrollY))), 250); };
    window.addEventListener("scroll", on, { passive: true });
    return () => { window.removeEventListener("scroll", on); window.clearTimeout(t); };
  }, [view?.instance.id, manuscript]);

  const run = useCallback(async (method: string, params: Record<string, unknown>): Promise<boolean> => {
    if (!view) return false;
    setBusy(true); setDoing(method);
    try {
      const out = await transport.request<View | unknown>(method, { id: view.instance.id, ...params });
      if (out && typeof out === "object" && "instance" in (out as View)) setView(out as View);
      else await loadView();
      setError("");
      void loadOv();  // the essays' steps and the month's usage move with every action
      return true;
    } catch (err) { setError((err as Error).message); return false; }
    finally { setBusy(false); setDoing(""); }
  }, [transport, view, loadView, loadOv]);

  // Once a workflow instance is open, the essay, workflow and step
  // drop-downs fold into one line naming all three (owner approved,
  // 2026-11-30: they filled the first phone screen); a tap opens them.
  // Opening them is a personal setting, kept in browser storage per
  // manuscript (`authorlm.wf.navOpen.<ms>`), so it survives a reload; the
  // choices themselves stay in the URL hash.
  const [navOpen, setNavOpen] = useOpen(`authorlm.wf.navOpen.${manuscript}`, false);
  if (!ov) return <div className="card">{error ? <span className="bad">{error}</span> : "Loading workflows…"}</div>;
  const inst = view?.instance;
  const shownStep = route.step && inst && ov.steps.indexOf(route.step) <= ov.steps.indexOf(inst.step) ? route.step : inst?.step || "";
  const setStep = (s: string) => onRoute({ ...route, essay: inst?.file || route.essay, instance: inst?.id || "", step: s === inst?.step ? "" : s });

  // The essay drop-down (owner's ask 2026-11-26: "Use standard UI controls
  // like drop-downs … to make workflows and tasks easily navigable"): the
  // essays with an open workflow first, then those whose workflows are all
  // done, then the rest. Its choice, with the instance and step, stays in
  // the URL hash, as before (App.tsx writes it from `route`).
  const inProgress = ov.essays.filter(e => e.open);
  const finished = ov.essays.filter(e => !e.open && e.instances.length);
  const notStarted = ov.essays.filter(e => !e.instances.length);
  const essayOption = (e: Essay) => {
    const at = e.instances.find(i => i.id === e.open) || e.instances[e.instances.length - 1];
    return <option key={e.file} value={e.file}>{short(e.file)}{at ? ` — ${at.kind} #${at.number} · ${STEP_WORDS[at.step]}` : ""}
      {e.instances.length > 1 ? ` (${e.instances.length})` : ""}</option>;
  };
  const startOpen = !essay?.instances.length;
  // The instance shown belongs to the chosen essay (a reply still in flight
  // for the essay left behind is not drawn under the new one).
  const here = !!(view && inst && inst.file === route.essay);
  // The unit waiting for the owner (or, with none, the walk's next one).
  const workUnits = [...(view?.walk?.units || []), ...(view?.wrapup?.items || [])];
  const current = workUnits.find(u => u.state === "pending")?.label || view?.walk?.next || "";
  const navFolded = here && !!inst && !navOpen;
  // The next action at the top of the page: what the gate waits for, as a
  // button. `scroll` buttons only bring the place into view.
  const to = (sel: string) => () => document.querySelector(sel)?.scrollIntoView({ behavior: "smooth", block: "start" });
  const L = view?.letter;
  const next: { label: string; go: () => void; scroll?: boolean; note?: string } | null = !view || !inst || shownStep !== inst.step ? null
    : view.job?.state === "running" ? null
    : inst.step === "letter" && L && !L.drafted ? { label: "Write the letter", go: () => void run("letter", {}) }
    : inst.step === "letter" && L && L.unruled.length ? { label: `Go to ${L.unruled[0]}`, scroll: true, note: `${L.unruled.length} finding(s) wait for your verdict.`, go: to(`#finding-${L.unruled[0]}`) }
    : inst.step === "filters" && view.checklist && !inst.filters_confirmed ? { label: "Choose the filter passes", scroll: true, go: to(".wf-checklist") }
    : inst.step === "wrapup" && view.wrapup && !view.wrapup.drafted ? { label: "Show the wrap-up", go: () => void run("wrapup", {}) }
    : inst.step === "lint" && !view.lint ? { label: "Run lint", scroll: true, go: to(".wf-lint") }
    : current ? { label: `Go to ${current}`, scroll: true, note: workUnits.some(u => u.state === "pending") ? `${current} waits for you.` : "",
        go: () => (document.getElementById(`unit-${current}`) || document.querySelector(".wf-walk-next") || document.querySelector(".wf-progress"))?.scrollIntoView({ behavior: "smooth", block: "start" }) }
    : null;
  const moving = asking && doing === "advance";

  return (
    <div className="wf">
      {error && <div className="status bad">{error}</div>}
      <div className="card wf-nav">
        {here && inst && <button className="wf-fold wf-nav-line" aria-expanded={!navFolded} onClick={() => setNavOpen(navFolded)}>
          <span aria-hidden="true">{navFolded ? "▸" : "▾"}</span>
          <span className="wf-nav-now">{short(inst.file)} · {inst.kind} #{inst.number} · {STEP_WORDS[shownStep] || shownStep}</span>
          <span className="muted wf-nav-change">{navFolded ? "Change" : "Fold"}</span></button>}
        {/* Exit and Archive (owner: "We need to have 'exit' and 'archive'
            buttons to clarify what is being done"). Exit leaves this
            workflow's view and changes nothing; Archive ends the instance
            for good (core.archive), after a confirmation, and never touches
            the essay file or its Doc tab. */}
        {here && inst && <div className="devedit-actions wf-exit-archive">
          <button className="pill" onClick={() => onRoute({ essay: "", instance: "", step: "" })}
            title="Leave this workflow's page; nothing changes">Exit</button>
          {!view?.archived && <button className="pill" disabled={busy} title="End this workflow instance for good"
            onClick={async () => {
              if (!window.confirm(`Archive ${inst.kind} #${inst.number} of ${short(inst.file)} for good?\n\nIt ends here: no more steps, nothing more lands. It stays on the record and is hidden from the lists (tick "Show archived" to see it). The essay file and its Doc tab are not touched.`)) return;
              if (await run("archive", {})) onRoute({ essay: "", instance: "", step: "" });
            }}>Archive…</button>}
          {view?.archived && <span className="muted">Archived</span>}
        </div>}
        {!navFolded && <>
        <label className="wf-field">Essay
          <select value={route.essay} aria-label="Essay" onChange={e => onRoute({ essay: e.target.value, instance: "", step: "" })}>
            {!route.essay && <option value="">Choose an essay — {inProgress.length} in progress</option>}
            {route.essay && !essay && <option value={route.essay}>{short(route.essay)} (not in this manuscript)</option>}
            {inProgress.length > 0 && <optgroup label="In progress">{inProgress.map(essayOption)}</optgroup>}
            {finished.length > 0 && <optgroup label="Done">{finished.map(essayOption)}</optgroup>}
            {notStarted.length > 0 && <optgroup label="Not started">{notStarted.map(essayOption)}</optgroup>}
          </select>
        </label>
        {/* Nothing chosen yet: the next thing to do is to pick up a workflow
            already under way, one tap each (ui.md: the main action first). */}
        {!route.essay && inProgress.length > 0 && <div className="devedit-actions">
          {inProgress.map(e => {
            const at = e.instances.find(i => i.id === e.open)!;
            return <button key={e.file} className="pill on wf-continue" onClick={() => onRoute({ essay: e.file, instance: "", step: "" })}>
              Continue {short(e.file)} · {STEP_WORDS[at.step]}</button>;
          })}
        </div>}
        {essay && essay.instances.length > 0 && <div className="wf-nav-row">
          <label className="wf-field">Workflow
            <select value={instanceId} aria-label="Workflow instance" onChange={e => onRoute({ essay: route.essay, instance: e.target.value, step: "" })}>
              {essay.instances.map(i => <option key={i.id} value={i.id}>{i.kind} #{i.number} · {i.archived ? "archived" : i.abandoned ? "abandoned" : STEP_WORDS[i.step]}</option>)}
            </select>
          </label>
          {here && inst && <label className="wf-field">Step
            <select value={shownStep} aria-label="Step" onChange={e => setStep(e.target.value)}>
              {ov.steps.map(s => {
                const reached = ov.steps.indexOf(s) <= ov.steps.indexOf(inst.step);
                return <option key={s} value={s} disabled={!reached}>{STEP_WORDS[s]}{s === inst.step ? " (current)" : reached ? " (done)" : ""}</option>;
              })}
            </select>
          </label>}
        </div>}
        {archivedCount > 0 && <label className="muted wf-show-archived"><input type="checkbox" checked={showArchived}
          onChange={e => setShowArchived(e.target.checked)} /> Show archived ({archivedCount})</label>}
        </>}
        {instanceId && !here && !error && <div className="muted">Loading the workflow…</div>}
        {here && view && inst && inst.step !== "done" && <div className="wf-gate">
          {/* The one next thing, as a button that does it, at the top of the
              page (owner, 2026-12-11: "all of the immediate next steps are
              always clear"): the gate's own words only when no button says
              it better, without the command-line and skip hints (Skip is in
              the panel below). */}
          {view.gate && next ? <>
              {next.note && <span className="muted">{next.note}</span>}
              <button className="pill on" disabled={busy && !next.scroll} onClick={next.go}>{next.label}</button></>
            : view.gate ? <span className="muted">{plainGate(view.gate, STEP_WORDS[view.next_step || ""])}</span>
            : <button className="pill on" disabled={busy} onClick={() => void run("advance", {})}>
                {moving ? `Moving on to ${STEP_WORDS[view.next_step || ""]}: landing this step's changes in the story and its Doc tab…` : `On to ${STEP_WORDS[view.next_step || ""]}`}</button>}
          {!view.gate && inst.step === "start" && !inst.brief && <span className="bad-note">No brief yet: the letter reads it. Write it below first.</span>}
          {/* Always in sight from the start to the end of construction, beside
              the button that moves on, not inside the switch panel below. */}
          {(["start", "letter"].includes(inst.step) || (inst.step === "construction" && !view.walk?.end)) &&
            <WalkChoice key={inst.id} inst={inst} ov={ov} run={run} busy={busy} />}
        </div>}
        {route.essay && essay && !essay.open && <details className="wf-start" key={route.essay} open={startOpen}>
          <summary>{startOpen ? "Start a workflow on this essay" : "Start a new workflow on this essay"}</summary>
          <div className="muted">The lists, engine, units and filters carry over from its last instance.</div>
          <div className="devedit-actions">
            <select value={startForm.kind} onChange={e => setStartForm(f => ({ ...f, kind: e.target.value }))} aria-label="Kind">
              {ov.kinds.map(k => <option key={k} value={k}>{k}</option>)}</select>
            <select value={startForm.engine} onChange={e => setStartForm(f => ({ ...f, engine: e.target.value }))} aria-label="Engine">
              <option value="">engine: carried over (or the default)</option>
              {ov.engines.map(k => <option key={k} value={k}>{k}{k === "openai-api" ? " (billed)" : ""}</option>)}</select>
            <input className="wf-input" value={startForm.model} placeholder="model (optional)" onChange={e => setStartForm(f => ({ ...f, model: e.target.value }))} />
          </div>
          <CostEstimate transport={transport} engine={startForm.engine} model={startForm.model} essay={route.essay} />
          <textarea className="devedit-edit" rows={3} value={startForm.brief} placeholder="The brief: what to build or improve, and what you think is wrong"
            onChange={e => setStartForm(f => ({ ...f, brief: e.target.value }))} />
          <button className="pill on" disabled={busy} onClick={async () => {
            setBusy(true);
            try {
              const r = await transport.request<{ id: string }>("start", { essay: route.essay, ...startForm });
              setStartForm(f => ({ ...f, brief: "" })); await loadOv(); onRoute({ essay: route.essay, instance: r.id, step: "" });
            } catch (err) { setError((err as Error).message); } finally { setBusy(false); }
          }}>Start workflow</button>
        </details>}
        <details className="wf-usage">
          <summary>Usage</summary>
          {here && view && <>
            <p>This instance: {usageLine(view.usage.instance)}</p>
            <p>This essay: {usageLine(view.usage.essay)}</p>
          </>}
          <p>{ov.usage.month_name}: {usageLine(ov.usage.month)}</p>
        </details>
      </div>

      {here && view && inst && <>
        <div className="card wf-head">
          {/* The essay and instance are named in the line at the top; here,
              folded, how it runs and the controls to change it. */}
          {view.protected && <div className="card-head"><span className="wf-tier must" title="register = &quot;protected&quot; in the toc">protected register</span></div>}
          {inst.engine === "openai-api" && <div className="muted">openai-api is billed: each turn's dollars are under Usage, above.</div>}
          {inst.engine === "openai-api" && inst.step !== "done" && <CostEstimate transport={transport} engine={inst.engine} model={inst.model} id={inst.id} />}
          {inst.step === "done" && <div className="muted">{inst.engine}{inst.model ? ` (${inst.model})` : ""} · {walkLabel(inst.construction_mode, inst.unit)}; filters {UNIT_WORDS[inst.filter_unit] || `by ${inst.filter_unit}`}</div>}
          {inst.step !== "done" && <details className="wf-settings">
            <summary><span className="muted">{inst.engine}{inst.model ? ` (${inst.model})` : ""} · {walkLabel(inst.construction_mode, inst.unit)}; filters {UNIT_WORDS[inst.filter_unit] || `by ${inst.filter_unit}`} — switch, skip a step, or start over</span></summary>
            <div className="devedit-actions">
              <select value={sw.engine || inst.engine} onChange={e => setSw(s => ({ ...s, engine: e.target.value }))} aria-label="Engine">
                {ov.engines.map(k => <option key={k} value={k}>{k}</option>)}</select>
              <input className="wf-input" placeholder={`model (now: ${inst.model || "default"})`} value={sw.model} onChange={e => setSw(s => ({ ...s, model: e.target.value }))} />
              <input className="wf-input" placeholder="why switch" value={sw.reason} onChange={e => setSw(s => ({ ...s, reason: e.target.value }))} />
              <button className="pill" disabled={busy} onClick={async () => {
                if (await run("engine", { engine: sw.engine || inst.engine, model: sw.model || null, reason: sw.reason })) setSw(s => ({ ...s, engine: "", model: "", reason: "" }));
              }}>Switch engine</button>
            </div>
            {sw.engine && sw.engine !== inst.engine && <CostEstimate transport={transport} engine={sw.engine} model={sw.model} id={inst.id} />}
            <div className="devedit-actions">
              <select value={sw.unit} onChange={e => setSw(s => ({ ...s, unit: e.target.value }))} aria-label="Unit">
                <option value="">unit: no change</option>{ov.units.map(u => <option key={u} value={u}>{UNIT_WORDS[u] || u}</option>)}</select>
              {inst.kind !== "new" && <select value={sw.mode} onChange={e => setSw(s => ({ ...s, mode: e.target.value }))} aria-label="Construction mode">
                <option value="">how construction walks: no change</option>{ov.modes.map(u => <option key={u} value={u}>{MODE_WORDS[u] || u}</option>)}</select>}
              <input className="wf-input" placeholder="why switch" value={sw.unitReason} onChange={e => setSw(s => ({ ...s, unitReason: e.target.value }))} />
              <button className="pill" disabled={busy || (!sw.unit && !sw.mode)} onClick={async () => {
                if (await run("unit", { unit: sw.unit || null, mode: sw.mode || null, reason: sw.unitReason })) setSw(s => ({ ...s, unit: "", mode: "", unitReason: "" }));
              }}>Switch</button>
            </div>
            <div className="devedit-actions">
              <select value={sw.skipTo} onChange={e => setSw(s => ({ ...s, skipTo: e.target.value }))} aria-label="Skip to">
                <option value="">skip to the next step</option>
                {ov.steps.slice(ov.steps.indexOf(inst.step) + 2).map(s => <option key={s} value={s}>skip to {STEP_WORDS[s]}</option>)}</select>
              <input className="wf-input wide" placeholder="one sentence: why skip" value={sw.skipReason} onChange={e => setSw(s => ({ ...s, skipReason: e.target.value }))} />
              <button className="pill" disabled={busy || !sw.skipReason.trim()} onClick={async () => {
                if (await run("skip", { reason: sw.skipReason, to: sw.skipTo || null })) setSw(s => ({ ...s, skipReason: "", skipTo: "" }));
              }}>Skip</button>
            </div>
            <RestartForm v={view} transport={transport} manuscript={manuscript} busy={busy}
              onStarted={async id => { await loadOv(); onRoute({ essay: inst.file, instance: id, step: "" }); }} />
          </details>}
          {view.abandoned && <div className="wf-abandoned">Abandoned at the {STEP_WORDS[view.abandoned.step] || view.abandoned.step} step: {view.abandoned.reason}
            {view.abandoned.successor && <> <button className="pill" onClick={() => onRoute({ essay: inst.file, instance: view.abandoned!.successor!, step: "" })}>Open the instance that replaced it</button></>}</div>}
          {view.restarted_from && <div className="muted">Started over from an abandoned instance: {view.restarted_from.reason}</div>}
          {view.skipped.some(d => (d.detail.skipped || []).length) && <ul className="muted">{view.skipped.filter(d => (d.detail.skipped || []).length).map(d => <li key={d.id}>Skipped {(d.detail.skipped || []).join(", ")}: {d.reason}</li>)}</ul>}
        </div>

        <BriefCard key={inst.id} v={view} run={run} asking={asking} manuscript={manuscript} />
        <PromoteCard v={view} run={run} asking={asking} manuscript={manuscript} />
        {view.job && <JobCard key={view.job.id} job={view.job} run={run}
          dismiss={() => void run("job_dismiss", { job: view.job!.id })} />}
        <LandingCard v={view} run={run} busy={busy} />
        {shownStep === "start" && <StartStep v={view} run={run} busy={busy} manuscript={manuscript} />}
        {shownStep === "letter" && <LetterStep v={view} run={run} busy={busy} asking={asking} manuscript={manuscript} />}
        {["construction", "wrapup", "filters"].includes(shownStep) && shownStep === inst.step &&
          <LetterInForce v={view} run={run} busy={busy} manuscript={manuscript} toLetter={() => setStep("letter")} />}
        {(shownStep === "construction" || shownStep === "filters") && shownStep === inst.step && view.walk && <>
          {shownStep === "filters" && view.checklist && <Checklist v={view} run={run} busy={busy} />}
          {(shownStep === "construction" || inst.filters_confirmed) &&
            <WalkStep v={view} run={run} busy={busy} manuscript={manuscript} showHidden={showHidden} setShowHidden={setShowHidden} />}
        </>}
        {shownStep === "wrapup" && shownStep === inst.step && view.wrapup &&
          <WrapupStep v={view} run={run} busy={busy} manuscript={manuscript} showHidden={showHidden} setShowHidden={setShowHidden} />}
        {shownStep === "lint" && inst.step === "lint" &&
          <LintStep key={inst.id} v={view} transport={transport} lintTransport={lintTransport} manuscript={manuscript} reload={loadView} />}
        {shownStep !== inst.step && !["start", "letter"].includes(shownStep) && <div className="card">
          <p className="muted">This step is behind the instance; its turns are on the record:</p>
          <ul>{view.turns.filter(t => t.step === shownStep).map(t => <li key={t.seq}>{t.unit_label || "—"} · {t.action}{t.reason ? ` · ${t.reason}` : ""}</li>)}</ul>
        </div>}
        {shownStep === "done" && <div className="card"><p>This instance is done.</p></div>}
      </>}
    </div>
  );
}
