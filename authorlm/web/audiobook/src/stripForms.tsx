// Merge forms on a strip's dialogue, seen in the strip editor (POST
// /api/comic: stripForms, ruleForm, mergeStrip → comic_page.dispatch). The
// strip's Doc tab holds the forms; the Merge forms page rules them too, and
// both read the same rulings. A line is named by its panel's key and its
// place `n` among the panel's lines, as everywhere in the strip editor.
//
// A ruling is not a strip edit: it changes nothing in the strip's file until
// Merge, so it stays off the strip's Undo stack; Clear ruling takes it back.
//
// When stripForms fails (the server is older than these methods, or the
// strip has no Doc yet) the editor shows none of this, quietly. A later
// reload that fails keeps what was shown.
//
// The forms are read again whenever the strip is (a line added, moved or
// deleted renumbers the lines a form names) and when the page comes back
// into view (a ruling made on the Merge forms page or in the Doc).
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
// proposal. When `old` is only part of the line, only that part changes;
// when the line no longer holds `old`, null (nothing to letter).
const squash = (t: string) => t.split(/\s+/).join(" ").trim();
export function proposedLine(line: string, f: StripForm): string | null {
  const words = f.ruling?.verdict === "edit" && f.ruling.text != null ? f.ruling.text : f.new;
  if (!f.old || squash(f.old) === squash(line)) return words;
  if (line.includes(f.old)) return line.replace(f.old, words);
  return null;
}

// A typed line break is kept as ` / ` (the lettering breaks the balloon's
// line there), as the strip's own line box does (comic.format_line): a
// ruling's text stays on one line (forms_page.decide).
export const oneLine = (t: string) => t.split("\n").map(r => r.trim()).filter(Boolean).join(" / ");

export const RULING_WORDS: Record<Verdict, string> = { accept: "accepted", edit: "edited", decline: "declined" };

export function useStripForms(t: Transport, stem: string) {
  const [data, setData] = useState<StripForms | null>(null);
  const loads = useRef(0);  // the newest load wins
  const load = useCallback(() => {
    const n = ++loads.current;
    return t.request<StripForms>("stripForms", { stem })
      .then(v => { if (n === loads.current) setData(v && Array.isArray(v.forms) ? v : null); })
      .catch(() => { /* quiet: keep what was shown, or nothing */ });
  }, [t, stem]);
  useEffect(() => {
    void load();
    const back = () => { if (document.visibilityState === "visible") void load(); };
    document.addEventListener("visibilitychange", back);
    window.addEventListener("focus", back);
    return () => { document.removeEventListener("visibilitychange", back); window.removeEventListener("focus", back); };
  }, [load]);
  const byLine = new Map<string, StripForm>((data?.forms || []).map(f => [formKey(f.panel, f.n), f]));
  return { data, load, byLine };
}

// What mergeStrip said (forms_page.merge: {stopped, message, accepted,
// modified, declined, warnings}), in a sentence: merged, or where it
// stopped and why. `stopped` is null when it landed; "strip" when merging
// would change a speaker or a panel's lines.
const STOP_WORDS: Record<string, string> = {
  conflict: "the file and the tab both changed", undecided: "forms still to rule", changed: "the tab changed",
  strip: "it would change a speaker or a panel's lines", stale: "a ruling is out of date", pull: "reading the tab", resolve: "writing the forms",
};
export function mergeWords(r: unknown): { ok: boolean; text: string } {
  const o = (r && typeof r === "object" ? r : {}) as Record<string, unknown>;
  const str = (k: string) => (typeof o[k] === "string" && (o[k] as string).trim() ? (o[k] as string).trim() : "");
  const count = (k: string) => (Array.isArray(o[k]) ? (o[k] as unknown[]).length : typeof o[k] === "number" ? (o[k] as number) : 0);
  const stopped = str("stopped");
  const message = str("message");
  const warnings = Array.isArray(o.warnings) ? (o.warnings as unknown[]).filter(w => typeof w === "string") as string[] : [];
  if (!stopped && ("stopped" in o || o.merged === true)) {
    const parts = [["accepted", "accepted"], ["modified", "edited"], ["declined", "declined"]]
      .map(([k, w]) => [count(k), w] as const).filter(([n]) => n > 0).map(([n, w]) => `${n} ${w}`);
    const tail = [message, ...warnings].filter(Boolean).join(" ");
    return { ok: true, text: `Merged${parts.length ? `: ${parts.join(", ")}` : ""}.${tail ? ` ${tail}` : ""}` };
  }
  const where = STOP_WORDS[stopped] || stopped;
  return { ok: false, text: `Merge stopped${where ? ` (${where})` : ""}${message ? `: ${message}` : "."}` };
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
    finally { await reloadStrip(); await reloadForms(); setMerging(false); }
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
// `onRule` throws when the ruling was not held; its words show here, and an
// Edit box stays open with what was typed.
export function ProposalMenu({ f, onRule }: { f: StripForm; onRule: (v: Verdict | null, text?: string) => Promise<void> }) {
  const [editing, setEditing] = useState(false);
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState("");
  const ruled = f.ruling?.verdict ?? null;
  const go = async (v: Verdict | null, text?: string): Promise<boolean> => {
    setBusy(true); setMsg("");
    try { await onRule(v, text); return true; }
    catch (e) { setMsg((e as Error).message); return false; }
    finally { setBusy(false); }
  };
  return <div className="comic-proposal" onPointerDown={e => e.stopPropagation()}>
    <div className="comic-menu-label">Proposal{f.origin ? ` · ${f.origin}` : ""}{ruled ? ` · ${RULING_WORDS[ruled]}` : " · not ruled"}</div>
    <p className="comic-proposal-diff"><s className="del">{f.old}</s> <b className="add">{ruled === "edit" && f.ruling?.text != null ? f.ruling.text : f.new}</b></p>
    {editing
      ? <EditBox seed={f.ruling?.verdict === "edit" && f.ruling.text != null ? f.ruling.text : f.new} busy={busy}
          onSave={async (text) => { if (await go("edit", oneLine(text))) setEditing(false); }} onCancel={() => { setMsg(""); setEditing(false); }} />
      : <div className="comic-menu-kinds">
          <button role="menuitemradio" aria-checked={ruled === "accept"} className={ruled === "accept" ? "on" : ""} disabled={busy} onClick={() => void go("accept")}>Accept</button>
          <button role="menuitemradio" aria-checked={ruled === "edit"} className={ruled === "edit" ? "on" : ""} disabled={busy} onClick={() => setEditing(true)}>Edit</button>
          <button role="menuitemradio" aria-checked={ruled === "decline"} className={ruled === "decline" ? "on" : ""} disabled={busy} onClick={() => void go("decline")}>Decline</button>
          <button role="menuitem" disabled={busy || !ruled} onClick={() => void go(null)}>Clear ruling</button>
        </div>}
    {msg && <div className="status bad comic-proposal-msg" role="alert">{msg}</div>}
  </div>;
}

function EditBox({ seed, busy, onSave, onCancel }: { seed: string; busy: boolean; onSave: (t: string) => void; onCancel: () => void }) {
  const [v, setV] = useState(seed);
  const [undo, setUndo] = useState<string[]>([]);
  const [redo, setRedo] = useState<string[]>([]);
  const set = (next: string) => { if (next === v) return; setUndo(u => [...u.slice(-199), v]); setRedo([]); setV(next); };
  const back = () => { const prev = undo[undo.length - 1]; if (prev === undefined) return; setUndo(u => u.slice(0, -1)); setRedo(r => [...r, v]); setV(prev); };
  const fwd = () => { const next = redo[redo.length - 1]; if (next === undefined) return; setRedo(r => r.slice(0, -1)); setUndo(u => [...u, v]); setV(next); };
  // Enter breaks the balloon's line there, typed as ` / `. ⌘Z and ⇧⌘Z
  // undo and redo in this box wherever the focus is inside it (its own
  // buttons too), never the strip.
  return <div className="comic-proposal-edit" onKeyDown={e => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "z") { e.preventDefault(); e.stopPropagation(); if (e.shiftKey) fwd(); else back(); }
      if (e.key === "Escape") { e.stopPropagation(); onCancel(); }
    }}>
    <textarea autoFocus value={v} aria-label="Your wording for this line" rows={Math.min(6, Math.max(2, Math.ceil(v.length / 34)))}
      onChange={e => set(e.target.value.includes("\n") ? oneLine(e.target.value) : e.target.value)}
      onKeyDown={e => {
        if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
          e.preventDefault();
          const el = e.currentTarget, a = el.selectionStart, b = el.selectionEnd;
          const next = `${v.slice(0, a).trimEnd()} / ${v.slice(b).trimStart()}`;
          set(next);
          const at = v.slice(0, a).trimEnd().length + 3;
          requestAnimationFrame(() => el.setSelectionRange(at, at));
        }
      }} />
    <div className="muted small">Enter breaks the balloon's line there (“ / ”).</div>
    <div className="comic-menu-kinds">
      <button disabled={!undo.length} onClick={back} aria-label="Undo in this box">↶ Undo</button>
      <button disabled={!redo.length} onClick={fwd} aria-label="Redo in this box">↷ Redo</button>
      <button className="on" disabled={busy || !v.trim()} onClick={() => onSave(v)}>{busy ? "…" : "Save edit"}</button>
      <button onClick={onCancel}>Cancel</button>
    </div>
  </div>;
}
