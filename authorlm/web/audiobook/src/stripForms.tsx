// Merge forms on a strip's dialogue, seen in the strip editor (POST
// /api/comic: stripForms, ruleForm, mergeStrip → comic_page.dispatch). The
// strip's Doc tab holds the forms; the Merge forms page rules them too, and
// both read the same rulings. A line is named by its panel's key and its
// place `n` among the panel's lines, as everywhere in the strip editor.
//
// A ruling is not a strip edit: it changes nothing in the strip's file until
// Merge, so it stays off the strip's Undo stack; Clear ruling takes it back.
//
// An initial stripForms failure (an older server, or a strip with no Doc)
// stays quiet. A failed refresh keeps the last review.
//
// State that survives a reload: "Show proposals" is a personal setting, in
// localStorage ("comic.showProposals").
import { useCallback, useEffect, useRef, useState } from "react";
import type { Transport } from "./transport";

export type Verdict = "accept" | "edit" | "decline";
export interface StripForm {
  id: string; panel: string; n: number; speaker: string; old: string; new: string; origin: string;
  ruling: { verdict: Verdict; text?: string | null } | null;
}
export interface StripForms { docUrl: string | null; tabUrl: string | null; formsUrl: string | null; forms: StripForm[]; }

export const SHOW_PROPOSALS_KEY = "comic.showProposals";
export const formKey = (panel: string | null, n: number) => `${panel ?? ""}#${n}`;

// The words a form would leave in its line: an edit's own text, else the
// proposal. When `old` is only part of the line, only that part changes.
export function proposedLine(line: string, f: StripForm): string {
  const words = f.ruling?.verdict === "edit" && f.ruling.text != null ? f.ruling.text : f.new;
  return f.old ? line.replace(f.old, () => words) : words;
}

export const RULING_WORDS: Record<Verdict, string> = { accept: "accepted", edit: "edited", decline: "declined" };

export function useStripForms(t: Transport, stem: string, lineRevision: number) {
  const [review, setReview] = useState<{ data: StripForms; lineRevision: number } | null>(null);
  const loads = useRef(0);  // the newest load wins
  const revision = useRef(lineRevision);
  revision.current = lineRevision;
  const load = useCallback(() => {
    const n = ++loads.current;
    const lineRevision = revision.current;
    return t.request<StripForms>("stripForms", { stem })
      .then(data => { if (n === loads.current && Array.isArray(data?.forms)) setReview({ data, lineRevision }); })
      .catch(() => {});
  }, [t, stem]);
  useEffect(() => { void load(); }, [load, lineRevision]);
  useEffect(() => {
    const onReturn = () => { if (document.visibilityState === "visible") void load(); };
    document.addEventListener("visibilitychange", onReturn);
    window.addEventListener("focus", onReturn);
    return () => {
      document.removeEventListener("visibilitychange", onReturn);
      window.removeEventListener("focus", onReturn);
    };
  }, [load]);
  // Once lines move, the last review may still describe a different balloon at each n.
  const forms = review?.lineRevision === lineRevision ? review.data.forms : [];
  const byLine = new Map<string, StripForm>(forms.map(f => [formKey(f.panel, f.n), f]));
  return { data: review?.data, load, byLine };
}

// What mergeStrip said, in a sentence: merged, or where it stopped and why.
export function mergeWords(r: unknown): { ok: boolean; text: string } {
  const o = (r && typeof r === "object" ? r : {}) as Record<string, unknown>;
  const str = (k: string) => (typeof o[k] === "string" && (o[k] as string).trim() ? (o[k] as string).trim() : "");
  const where = str("stopped") || str("stage") || str("where");
  const why = str("why") || str("reason") || str("error") || str("message") || str("note");
  const ok = o.merged === true || o.ok === true || str("state") === "merged";
  if (ok) return { ok, text: why ? `Merged. ${why}` : "Merged." };
  return { ok, text: `Merge stopped${where ? ` at ${where}` : ""}${why ? `: ${why}` : "."}` };
}

// The strip's Doc tab, and when forms wait: how many, the Merge forms page,
// and Merge.
export function FormsBar({ t, stem, data, reloadForms, reloadStrip }: {
  t: Transport; stem: string; data: StripForms; reloadForms: () => Promise<void> | void; reloadStrip: () => Promise<void> | void;
}) {
  const [merging, setMerging] = useState(false);
  const [said, setSaid] = useState<{ ok: boolean; text: string } | null>(null);
  const tab = data.tabUrl || data.docUrl;
  const waiting = data.forms.length;
  const unruled = data.forms.filter(f => !f.ruling).length;
  const merge = async () => {
    setMerging(true); setSaid(null);
    try { setSaid(mergeWords(await t.request("mergeStrip", { stem }))); }
    catch (e) { setSaid({ ok: false, text: `Merge stopped: ${(e as Error).message}` }); }
    finally {
      try { await reloadStrip(); await reloadForms(); }
      finally { setMerging(false); }
    }
  };
  if (!tab && !waiting && !said) return null;
  return <>
    <div className="comic-forms-bar">
      {tab && <a className="pill" href={tab} target="_blank" rel="noreferrer">Doc tab ↗</a>}
      {waiting > 0 && <>
        <span className="badge comic-forms-count">{waiting} proposal{waiting === 1 ? "" : "s"} waiting{unruled < waiting ? ` · ${waiting - unruled} ruled` : ""}</span>
        {data.formsUrl && <a className="pill" href={data.formsUrl} target="_blank" rel="noreferrer">Merge forms page ↗</a>}
        <button className="btn take" disabled={merging} onClick={() => void merge()}
          title="Write the ruled forms into the strip and the Doc tab">{merging ? <><span className="spin dark" /> merging…</> : "Merge"}</button>
      </>}
    </div>
    {said && <div className={`status${said.ok ? "" : " bad"}`} role="status">{said.text} <button className="linkish" onClick={() => setSaid(null)}>dismiss</button></div>}
  </>;
}

// The proposal's part of the balloon menu: what it proposes, and the four
// rulings. Edit opens a box seeded with the proposal, with its own Undo and
// Redo (buttons and ⌘Z / ⇧⌘Z inside the box).
export function ProposalMenu({ f, onRule }: { f: StripForm; onRule: (v: Verdict | null, text?: string) => Promise<boolean> }) {
  const [editing, setEditing] = useState(false);
  const [busy, setBusy] = useState(false);
  const ruled = f.ruling?.verdict ?? null;
  const go = async (v: Verdict | null, text?: string) => { setBusy(true); try { return await onRule(v, text); } finally { setBusy(false); } };
  return <div className="comic-proposal" onPointerDown={e => e.stopPropagation()}>
    <div className="comic-menu-label">Proposal{f.origin ? ` · ${f.origin}` : ""}{ruled ? ` · ${RULING_WORDS[ruled]}` : " · not ruled"}</div>
    <p className="comic-proposal-diff"><s className="del">{f.old}</s> <b className="add">{ruled === "edit" && f.ruling?.text != null ? f.ruling.text : f.new}</b></p>
    {editing
      ? <EditBox seed={f.ruling?.verdict === "edit" && f.ruling.text != null ? f.ruling.text : f.new} busy={busy}
          onSave={async (text) => { if (await go("edit", text)) setEditing(false); }} onCancel={() => setEditing(false)} />
      : <div className="comic-menu-kinds">
          <button role="menuitemradio" aria-checked={ruled === "accept"} className={ruled === "accept" ? "on" : ""} disabled={busy} onClick={() => void go("accept")}>Accept</button>
          <button role="menuitemradio" aria-checked={ruled === "edit"} className={ruled === "edit" ? "on" : ""} disabled={busy} onClick={() => setEditing(true)}>Edit</button>
          <button role="menuitemradio" aria-checked={ruled === "decline"} className={ruled === "decline" ? "on" : ""} disabled={busy} onClick={() => void go("decline")}>Decline</button>
          <button role="menuitem" disabled={busy || !ruled} onClick={() => void go(null)}>Clear ruling</button>
        </div>}
  </div>;
}

function EditBox({ seed, busy, onSave, onCancel }: { seed: string; busy: boolean; onSave: (t: string) => void; onCancel: () => void }) {
  const [v, setV] = useState(seed);
  const [undo, setUndo] = useState<string[]>([]);
  const [redo, setRedo] = useState<string[]>([]);
  const set = (next: string) => { if (next === v) return; setUndo(u => [...u.slice(-199), v]); setRedo([]); setV(next); };
  const back = () => { const prev = undo[undo.length - 1]; if (prev === undefined) return; setUndo(u => u.slice(0, -1)); setRedo(r => [...r, v]); setV(prev); };
  const fwd = () => { const next = redo[redo.length - 1]; if (next === undefined) return; setRedo(r => r.slice(0, -1)); setUndo(u => [...u, v]); setV(next); };
  return <div className="comic-proposal-edit" onKeyDown={e => {
    if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "z") { e.preventDefault(); e.stopPropagation(); if (e.shiftKey) fwd(); else back(); }
    if (e.key === "Escape") { e.stopPropagation(); onCancel(); }
  }}>
    <textarea autoFocus value={v} aria-label="Your wording for this line" rows={Math.min(6, Math.max(2, Math.ceil(v.length / 34)))}
      onChange={e => set(e.target.value)} />
    <div className="comic-menu-kinds">
      <button disabled={!undo.length} onClick={back} aria-label="Undo in this box">↶ Undo</button>
      <button disabled={!redo.length} onClick={fwd} aria-label="Redo in this box">↷ Redo</button>
      <button className="on" disabled={busy || !v.trim()} onClick={() => onSave(v)}>{busy ? "…" : "Save edit"}</button>
      <button onClick={onCancel}>Cancel</button>
    </div>
  </div>;
}
