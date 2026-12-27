// The strip editor (POST /api/comic → comic_page.dispatch). A comic series is
// a manuscript; a strip is one file. The art is word-free; balloons, captions
// and sound effects are drawn here over it (comicDraw.ts) and flattened to
// PNGs only on export.
//
// State that survives a reload: the open strip lives in the URL hash
// (#<manuscript>/comic:<stem>, App.tsx), because it names what is being looked
// at; row or stack view is a personal setting, in localStorage
// ("comic.view"). Merge forms on the dialogue: stripForms.tsx.
import { useCallback, useEffect, useRef, useState } from "react";
import type { Transport } from "./transport";
import { useAudioEpoch } from "./audioGain";
import { FormsBar, ProposalMenu, RULING_WORDS, SHOW_PROPOSALS_KEY, formKey, proposedLine, useStripForms, type StripForm, type Verdict } from "./stripForms";
import { S, autoPlace, boxesFor, drawPanel, figureSpots, stagingSpots, fit, fitParts, fontFor, neck, scriptText, outline, tail, tailBase, loadFaces, type Box, type Kind, type Line, type PanelLayout, type Row } from "./comicDraw";

interface Cand { name: string; n: string; url: string; }
interface Panel { index: number; key: string | null; hidden: boolean; description: string; cast: string[]; art: string | null; artUrl: string | null; candidates: Cand[]; lines: (Line & { lineno: number })[]; }
interface TakePanel { description: string; cast: string[]; lines: { kind: Kind; speaker: string; text: string }[]; }
interface Take { name: string; summary: string; inUse: boolean; casting: string; ending: string; postText: string; note: string; panels: TakePanel[]; }
interface Finding { level: "stop" | "warn"; where: string; text: string; }
interface Series { series: { title: string }; names?: Record<string, string>; lettering: { dialogue_font: string; sfx_font: string; uppercase: boolean }; branding: { signature: string; site: string; title_bar: boolean }; export: { panel_px: number; gutter_px: number }; }
interface Strip { stem: string; title: string; stripTitle: string; number: string; exchange: string; takes: Take[]; post: string; panels: Panel[]; layout: { panels: Record<string, PanelLayout> }; series: Series; castIds: string[]; checks: Finding[]; exports: Record<string, string>; exportsStale: boolean; review: string; }
interface CastMember { id: string; key: string | null; description: string; picked: string | null; pickedUrl: string | null; candidates: Cand[]; }
interface SeriesInfo { name: string; series: Series; cast: CastMember[]; strips: { stem: string; title: string; state: string; panels: number; takes: number; exported: boolean }[]; }
// `progress` is a render's: how many of its images have landed so far.
interface Job { id: string; kind: string; state: "running" | "done" | "failed" | "missing"; error: string; result: unknown; progress?: { done: number; of: number; written: string[] }; }
interface CommentItem { id: string; comment: string; state: string; outcome: string | null; answer: string | null; error: string | null; proposal: { outcome: string; proposed: string | null; note: string | null; panel: number | null; line: number | null } | null; applied: unknown; }
interface Thread { thread: string; anchor: string; dismissed: boolean; items: CommentItem[]; }
// `panel` is the key of the one panel a step changes; a step without one
// (moving, deleting or restoring a panel) changes the strip as a whole.
interface Step { label: string; undo: () => Promise<void>; redo: () => Promise<void>; panel?: string; }
type Sel = { panel: number; kind: "balloon" | "sfx"; n: number } | null;
type Drag = { panel: number; target: "balloon" | "sfx"; n: number; mode: "move" | "size" | "tail" | "base" | "rotate" | "move2" | "size2"; x0: number; y0: number; box: Box } | null;

const KINDS: Kind[] = ["speech", "thought", "shout", "whisper", "caption", "sfx"];
const VIEW_KEY = "comic.view";
// Which manuscript's tabs the Sources card is showing: a personal setting,
// so browser storage (per origin), not the URL.
const SOURCE_MS_KEY = "comic.sourcesManuscript";
interface SourceTab { file: string; title: string; words: number; }
interface SourcesInfo { chosen: Record<string, string[]>; manuscripts: { name: string; tabs: SourceTab[] }[]; }
interface Variant { text: string; note: string; source: string; }
interface VariantSet { panel: number; n: number; line: string; variants: Variant[]; }

// `onLanded` fires while a job still runs, when another of its images has
// landed, so the page shows each image without waiting for the rest.
function useJobs(t: Transport, onDone: (j: Job) => void, onLanded?: (j: Job) => void) {
  const [jobs, setJobs] = useState<Record<string, Job>>({});
  const pending = Object.values(jobs).filter(j => j.state === "running").map(j => j.id);
  const done = useRef(onDone); done.current = onDone;
  const landed = useRef(onLanded); landed.current = onLanded;
  const seen = useRef<Record<string, number>>({});
  useEffect(() => {
    if (!pending.length) return;
    const timer = window.setInterval(async () => {
      const got = await t.request<Record<string, Job>>("jobs", { ids: pending }).catch(() => null);
      if (!got) return;
      setJobs(prev => ({ ...prev, ...got }));
      for (const j of Object.values(got)) {
        if (j.state !== "running") { done.current(j); continue; }
        const n = j.progress?.done ?? 0;
        if (n > (seen.current[j.id] ?? 0)) { seen.current[j.id] = n; landed.current?.(j); }
      }
    }, 1500);
    return () => window.clearInterval(timer);
  }, [pending.join(","), t]);
  // A job that finished (or failed) before its reply arrived is never
  // polled, so it reports here.
  // Which panel a job works on, when it works on one, so each panel's
  // buttons wait only for their own panel's render or look.
  const panelOf = useRef<Record<string, number>>({});
  const add = (j: Job, panel?: number) => {
    if (panel != null) panelOf.current[j.id] = panel;
    setJobs(prev => ({ ...prev, [j.id]: j })); if (j.state !== "running") done.current(j);
  };
  const live = (kind: string, panel?: number) => Object.values(jobs).filter(j => j.kind === kind && j.state === "running"
    && (panel == null || panelOf.current[j.id] === panel));
  const running = (kind: string, panel?: number) => live(kind, panel).length > 0;
  // "Rendering 1/2…" while a job of this kind has said how far it is.
  const label = (kind: string, verb: string, panel?: number) => {
    const j = live(kind, panel)[0];
    return j?.progress ? `${verb} ${j.progress.done}/${j.progress.of}…` : `${verb}…`;
  };
  return { jobs, add, running, label };
}

export function Comic({ transport: t, manuscript, stem, onStem }: { transport: Transport; manuscript: string; stem: string; onStem: (s: string) => void }) {
  const [info, setInfo] = useState<SeriesInfo | null>(null);
  const [error, setError] = useState("");
  const infoLoads = useRef(0);  // the newest series load wins, as for a strip
  const loadInfo = useCallback(() => {
    const n = ++infoLoads.current;
    return t.request<SeriesInfo>("series", {}).then(v => { if (n === infoLoads.current) setInfo(v); })
      .catch(e => { if (n === infoLoads.current) setError((e as Error).message); });
  }, [t]);
  useEffect(() => { void loadInfo(); }, [loadInfo, manuscript]);
  if (error) return <div className="status bad">{error}</div>;
  if (!info) return <div className="boot">Opening the series…</div>;
  // The open strip and its tab live in the URL (#<ms>/comic:<stem>[/<tab>]):
  // they name what is being looked at, so a reload or a shared link opens there.
  const [open, tabName = "strip"] = stem.split("/");
  const tab = (STRIP_TABS.some(x => x[0] === tabName) ? tabName : "strip") as StripTab;
  if (open) return <StripEditor key={open} t={t} stem={open} tab={tab} onTab={x => onStem(x === "strip" ? open : `${open}/${x}`)}
    info={info} onBack={() => { onStem(""); void loadInfo(); }} />;
  return <SeriesHome t={t} info={info} onOpen={onStem} reload={loadInfo} />;
}

// ------------------------------------------------------------------ series

function SeriesHome({ t, info, onOpen, reload }: { t: Transport; info: SeriesInfo; onOpen: (s: string) => void; reload: () => void }) {
  const [title, setTitle] = useState("");
  const [exchange, setExchange] = useState("");
  const [busy, setBusy] = useState("");
  const [err, setErr] = useState("");
  const { add, running, label } = useJobs(t, j => { if (j.state !== "done") setErr(j.error); reload(); }, () => reload());
  const create = async () => {
    setBusy("new"); setErr("");
    try { const r = await t.request<{ stem: string }>("newStrip", { title, exchange }); onOpen(r.stem); }
    catch (e) { setErr((e as Error).message); } finally { setBusy(""); }
  };
  return (
    <div className="comic">
      <h2 className="display">{info.series.series.title || info.name}</h2>
      {err && <div className="status bad">{err}</div>}
      <section className="comic-card">
        <h3>Strips</h3>
        {info.strips.length === 0 && <p className="muted">No strips yet.</p>}
        <ul className="comic-strips">
          {info.strips.map(s => <li key={s.stem}><button className="linkish" onClick={() => onOpen(s.stem)}>{s.title || s.stem}</button>
            <span className="muted"> · {s.state === "picked" ? `${s.panels} panels` : s.state === "takes" ? `${s.takes} takes to pick from` : "exchange only"}{s.exported ? " · exported" : ""}</span></li>)}
        </ul>
      </section>
      <section className="comic-card">
        <h3>New strip</h3>
        <label className="comic-field">Title<input value={title} onChange={e => setTitle(e.target.value)} placeholder="A few words" /></label>
        <label className="comic-field">Exchange (anonymised: speakers are letters; mark the author's side "(owner)" in the speakers list)
          <textarea rows={10} value={exchange} onChange={e => setExchange(e.target.value)}
            placeholder={"topic: …\nspeakers:\n- A: a Muslim commenter\n- B: the author (owner)\nA: …\nB: …"} /></label>
        <button className="btn take" disabled={!title.trim() || !exchange.trim() || busy === "new"} onClick={create}>Create the strip</button>
      </section>
      <SourcesCard t={t} />
      <section className="comic-card">
        <h3>Cast</h3>
        <p className="muted">Each character's sheet is what every panel draws them from. Pick one candidate per character.</p>
        <div className="comic-cast">
          {info.cast.map(c => <CastCard key={c.id} t={t} c={c} busy={running("sheet")} busyLabel={label("sheet", "Rendering")} onJob={add} reload={reload} />)}
        </div>
      </section>
    </div>
  );
}

// Tabs from other manuscripts whose writing every model turn on this series
// reads (drafting, review, comments, other ways to say a line). Saved in
// series.toml's [sources] as soon as a box is ticked.
function SourcesCard({ t }: { t: Transport }) {
  const [info, setInfo] = useState<SourcesInfo | null>(null);
  const [ms, setMs] = useState(() => localStorage.getItem(SOURCE_MS_KEY) || "");
  const [err, setErr] = useState("");
  const [saving, setSaving] = useState(false);
  useEffect(() => { t.request<SourcesInfo>("sources", {}).then(setInfo).catch(e => setErr((e as Error).message)); }, [t]);
  useEffect(() => { if (ms) localStorage.setItem(SOURCE_MS_KEY, ms); }, [ms]);
  if (!info) return <section className="comic-card"><h3>Sources</h3><p className="muted">{err || "Loading…"}</p></section>;
  const shown = info.manuscripts.find(m => m.name === ms) || info.manuscripts.find(m => info.chosen[m.name]) || info.manuscripts[0];
  const picked = new Set(shown ? info.chosen[shown.name] || [] : []);
  const toggle = async (file: string) => {
    if (!shown) return;
    const next = new Set(picked); if (next.has(file)) next.delete(file); else next.add(file);
    // Only manuscripts that still exist are sent; one tick saves at a time.
    const known = Object.fromEntries(Object.entries(info.chosen).filter(([n]) => info.manuscripts.some(m => m.name === n)));
    setSaving(true); setErr("");
    try { setInfo({ ...info, ...(await t.request<{ chosen: Record<string, string[]> }>("setSources", { sources: { ...known, [shown.name]: [...next] } })) }); }
    catch (e) { setErr((e as Error).message); } finally { setSaving(false); }
  };
  const words = (name: string) => (info.chosen[name] || []).reduce((n, f) => n + (info.manuscripts.find(m => m.name === name)?.tabs.find(t => t.file === f)?.words || 0), 0);
  return (
    <section className="comic-card comic-sources" aria-label="Sources">
      <h3>Sources</h3>
      <p className="muted small">Your own writing for the series to draw its phrasing from: drafting, the review, comments and “Other ways to say this” all read the tabs ticked here.</p>
      {err && <div className="status bad">{err}</div>}
      {Object.keys(info.chosen).length > 0 && <p className="small">In use: {Object.entries(info.chosen).map(([n, f]) => `${n} (${f.length} tab${f.length === 1 ? "" : "s"}, about ${words(n).toLocaleString()} words)`).join("; ")}</p>}
      <label className="comic-field">Manuscript
        <select value={shown?.name || ""} onChange={e => setMs(e.target.value)}>
          {info.manuscripts.map(m => <option key={m.name} value={m.name}>{m.name}{info.chosen[m.name] ? ` · ${info.chosen[m.name].length} ticked` : ""}</option>)}
        </select></label>
      {shown && <ul className="comic-source-tabs">
        {shown.tabs.map(tb => <li key={tb.file}><label><input type="checkbox" disabled={saving} checked={picked.has(tb.file)} onChange={() => void toggle(tb.file)} /> {tb.title} <span className="muted small">({tb.file}, {tb.words.toLocaleString()} words)</span></label></li>)}
      </ul>}
    </section>
  );
}

function CastCard({ t, c, busy, busyLabel, onJob, reload }: { t: Transport; c: CastMember; busy: boolean; busyLabel: string; onJob: (j: Job) => void; reload: () => void }) {
  const [note, setNote] = useState("");
  const [from, setFrom] = useState("");
  const [err, setErr] = useState("");
  const go = async () => {
    setErr("");
    try { onJob(await t.request<Job>("renderSheet", { cast: c.id, note, from: from || undefined, count: 2 })); }
    catch (e) { setErr((e as Error).message); }
  };
  return (
    <div className="comic-castcard">
      <b>{c.id}</b>
      {c.pickedUrl ? <img src={c.pickedUrl} alt={`${c.id}, picked sheet`} /> : <div className="comic-noart">no sheet picked</div>}
      <details><summary className="muted">Description</summary><p className="small">{c.description}</p></details>
      {c.candidates.length > 0 && <div className="comic-cands">
        {c.candidates.map(x => <figure key={x.name} className={x.name === c.picked ? "on" : ""}>
          <img src={x.url} alt={`candidate ${x.n}`} /><figcaption>{x.n}{x.name === c.picked ? " · picked" : <button className="linkish" onClick={() => t.request("pickSheet", { cast: c.id, name: x.name }).then(reload)}>pick</button>}</figcaption></figure>)}
      </div>}
      <input value={note} onChange={e => setNote(e.target.value)} placeholder="Note for this render (optional)" />
      <input value={from} onChange={e => setFrom(e.target.value)} placeholder="Start from an image file (path, optional)" />
      <button className="btn" disabled={busy} onClick={go}>{busy ? busyLabel : "Render 2"}</button>
      {err && <div className="status bad">{err}</div>}
    </div>
  );
}

// Whether a card is open: a personal setting, so browser storage, one key
// per card for every strip (comic.fold.<card>); folded unless opened.
function useFold(card: string): [boolean, () => void] {
  const key = `comic.fold.${card}`;
  const [open, setOpen] = useState(() => localStorage.getItem(key) === "open");
  const toggle = () => setOpen(o => { localStorage.setItem(key, o ? "folded" : "open"); return !o; });
  return [open, toggle];
}

interface Fitted { panel: number; figures: { name: string; head_x: number; head_y: number; mouth_x: number; mouth_y: number }[]; }

// ------------------------------------------------------------------ strip

type StripTab = "strip" | "voices" | "publish";
// One tab per job on a strip: making it, its sound for the Short, publishing it.
const STRIP_TABS: [StripTab, string][] = [["strip", "Strip"], ["voices", "Voices and music"], ["publish", "Publish"]];

function StripEditor({ t, stem, tab, onTab, info, onBack }: { t: Transport; stem: string; tab: StripTab; onTab: (x: StripTab) => void; info: SeriesInfo; onBack: () => void }) {
  const [s, setS] = useState<Strip | null>(null);
  const [err, setErr] = useState("");
  const [note, setNote] = useState("");
  // Only the newest load may set the strip: reloads overlap (an image
  // landing, a save, a pick), and one that answers late must not put an
  // older strip back on screen.
  const loads = useRef(0);
  const load = useCallback(() => {
    const n = ++loads.current;
    return t.request<Strip>("strip", { stem }).then(v => { if (n === loads.current) setS(v); })
      .catch(e => { if (n === loads.current) setErr((e as Error).message); });
  }, [t, stem]);
  useEffect(() => { void load(); }, [load]);
  const forms = useStripForms(t, stem);
  // Every strip load reads the forms again: a line added, moved or deleted
  // changes which line a form's place names.
  useEffect(() => { if (s) void forms.load(); }, [s]);  // eslint-disable-line react-hooks/exhaustive-deps
  const [variants, setVariants] = useState<VariantSet | null>(null);
  // Looks that came back, oldest first: two can land in one poll.
  const [fitted, setFitted] = useState<Fitted[]>([]);
  const { add, running, label } = useJobs(t, j => {
    if (j.state !== "done") setErr(`${j.kind}: ${j.error}`);
    if (j.kind === "variants" && j.state === "done") setVariants(j.result as VariantSet);
    if (j.kind === "fit" && j.state === "done") setFitted(f => [...f, j.result as Fitted]);
    // A draft whose review failed is still a draft; say why the review is missing.
    const r = j.result as { review?: string } | null;
    if (j.kind === "draft" && j.state === "done" && r?.review && r.review !== "done") setErr(`The takes are in, but ${r.review}`);
    void load();
  }, () => void load());
  // One model job at a time on a strip: a review that finishes late must not
  // land on a draft or pick made while it ran.
  const busy = running("draft") || running("review");
  const call = async <T,>(method: string, params: Record<string, unknown>): Promise<T | undefined> => {
    try { const r = await t.request<T>(method, { stem, ...params }); return r; }
    catch (e) { setErr((e as Error).message); return undefined; }
  };
  if (!s) return <div className="boot">{err || "Opening the strip…"}</div>;
  return (
    <div className="comic">
      <div className="comic-head">
        <button className="linkish" onClick={onBack}>← {info.series.series.title || info.name}</button>
        <TitleEdit s={s} call={call} reload={load} />
      </div>
      {forms.data && <FormsBar t={t} stem={stem} data={forms.data} reloadForms={forms.load} reloadStrip={load} />}
      {err && <div className="status bad" role="alert">{err} <button className="linkish" onClick={() => setErr("")}>dismiss</button></div>}
      {note && <div className="status" role="status">{note} <button className="linkish" onClick={() => setNote("")}>dismiss</button></div>}
      <div className="nar-tabs comic-tabs" role="tablist" aria-label="Strip">
        {STRIP_TABS.map(([k, name]) => <button key={k} role="tab" aria-selected={tab === k} className={`pill${tab === k ? " on" : ""}`} onClick={() => onTab(k)}>{name}</button>)}
      </div>
      {tab === "voices" && <VoicesCard t={t} s={s} />}
      {tab === "publish" && <PublishTab t={t} s={s} setNote={setNote} addJob={add} uploading={running("youtube")} goStrip={() => onTab("strip")} />}
      {/* Kept mounted while another tab shows: its undo history lives here. */}
      <div hidden={tab !== "strip"}>
      <ExchangeBox s={s} call={call} reload={load} />
      {(s.review || s.panels.length > 0 || s.takes.length > 0) && <ReviewCard s={s} busy={busy}
        onReview={async () => { const j = await call<Job>("review", { target: s.panels.length ? "strip" : "takes" }); if (j) add(j); }} />}
      {(!s.panels.length || s.takes.length > 0) && <TakesCard s={s} busy={busy} drafting={running("draft")}
        onDraft={async () => { const j = await call<Job>("draft", {}); if (j) add(j); }}
        onPick={async (i) => { await call("pickTake", { take: i + 1 }); await load(); }} />}
      {s.panels.length > 0 && <StripCanvas t={t} s={s} call={call} reload={load} addJob={add} running={running} renderLabel={(panel: number) => label("render", "Rendering", panel)} setNote={setNote}
        variants={variants} clearVariants={() => setVariants(null)} fitted={fitted} clearFitted={() => setFitted([])}
        formsByLine={forms.byLine}
        // Thrown, not caught by `call`: the menu shows why a ruling was not held.
        onRule={async (f, verdict, text) => { await t.request("ruleForm", { stem, id: f.id, verdict, ...(text != null ? { text } : {}) }); await forms.load(); }} />}
      </div>
    </div>
  );
}

// Publishing in one place: the button, where it has got to, and the
// Community post kit. The export itself stays on the Strip tab, beside the art.
function PublishTab({ t, s, setNote, addJob, uploading, goStrip }: { t: Transport; s: Strip; setNote: (n: string) => void; addJob: (j: Job) => void; uploading: boolean; goStrip: () => void }) {
  const [tick, setTick] = useState(0);
  return <>
    <div className="comic-toolbar" role="toolbar" aria-label="Publish">
      <PublishButton t={t} s={s} setNote={setNote} onPublished={() => setTick(n => n + 1)} addJob={addJob} />
      {(!s.exports.row || s.exportsStale) && <button className="linkish small" onClick={goStrip}>Go to the Strip tab to export</button>}
    </div>
    <PublishStatus t={t} stem={s.stem} tick={tick} addJob={addJob} uploading={uploading} />
    <CommunityKit t={t} stem={s.stem} tick={tick} />
  </>;
}

// The strip's title, renamed in place; the number in the series stays.
function TitleEdit({ s, call, reload }: { s: Strip; call: <T>(m: string, p: Record<string, unknown>) => Promise<T | undefined>; reload: () => void }) {
  const name = s.title.replace(/^#\s*\d+\s*·\s*/, "");
  const [text, setText] = useState<string | null>(null);
  if (text == null) return <h2 className="display">{s.title} <button className="linkish small" onClick={() => setText(name)}>Rename</button></h2>;
  const save = async () => { if (text.trim() && text.trim() !== name) { await call("setTitle", { title: text.trim() }); reload(); } setText(null); };
  return (
    <h2 className="display comic-title-edit">{s.number ? `#${s.number} · ` : ""}
      <input autoFocus value={text} onChange={e => setText(e.target.value)} aria-label="Strip title"
        onKeyDown={e => { if (e.key === "Enter") void save(); if (e.key === "Escape") setText(null); }} />
      <button className="btn" disabled={!text.trim()} onClick={save}>Save</button>
      <button className="linkish small" onClick={() => setText(null)}>Cancel</button></h2>
  );
}

function ExchangeBox({ s, call, reload }: { s: Strip; call: <T>(m: string, p: Record<string, unknown>) => Promise<T | undefined>; reload: () => void }) {
  const [text, setText] = useState(s.exchange);
  const [open, setOpen] = useState(!s.panels.length);
  useEffect(() => setText(s.exchange), [s.exchange]);
  const topic = (s.exchange.split("\n").find(r => r.toLowerCase().startsWith("topic:")) || "").slice(6).trim();
  return (
    <section className="comic-card">
      <div className="comic-take-head">
        <h3><button className="linkish" onClick={() => setOpen(o => !o)} aria-expanded={open}>{open ? "▾" : "▸"} Exchange</button></h3>
        {!open && <button className="btn" onClick={() => setOpen(true)}>Edit the exchange</button>}
      </div>
      {!open && topic && <p className="small muted comic-fold-summary">{topic}</p>}
      {open && <>
        <textarea rows={10} value={text} onChange={e => setText(e.target.value)} aria-label="Exchange" />
        <button className="btn" disabled={text === s.exchange} onClick={async () => { await call("setExchange", { text }); reload(); }}>Save the exchange</button>
      </>}
    </section>
  );
}

// The independent review (comic_page.review): it runs after every draft,
// and on the picked strip when asked. Its rewrites are takes below.
function ReviewCard({ s, busy, onReview }: { s: Strip; busy: boolean; onReview: () => void }) {
  const [open, toggle] = useFold("review");
  const rows = s.review.split("\n").map(r => r.trim()).filter(Boolean);
  const field = (k: string) => rows.filter(r => r.startsWith(`${k}:`)).map(r => r.slice(k.length + 1).trim());
  const findings = rows.filter(r => r.startsWith("- ")).map(r => r.slice(2));
  const target = s.panels.length ? "strip" : "takes";
  // The reviewer writes its summary in the same reply as the verdict; a
  // review from before summaries were asked for shows its verdict's opening.
  const summary = field("summary")[0] || (field("verdict")[0] || "").split(/(?<=[.!?])\s/)[0];
  return (
    <section className="comic-card comic-review" aria-label="Review">
      <div className="comic-take-head"><h3><button className="linkish" onClick={toggle} aria-expanded={open}>{open ? "▾" : "▸"} Review</button></h3>
        <button className="btn" disabled={busy || (!s.takes.length && !s.panels.length)} onClick={onReview}>
          {busy ? "Reviewing…" : s.review ? `Review the ${target} again` : `Review the ${target}`}</button></div>
      {!s.review && <p className="small muted">An independent editor reads the {target} against the series brief and the exchange.</p>}
      {!open && summary && <p className="small comic-fold-summary">{summary}</p>}
      {open && <>
        {field("verdict").map((v, i) => <p key={i}><b>{v}</b></p>)}
        {findings.length > 0 && <ul className="small">{findings.map((f, i) => <li key={i}>{f}</li>)}</ul>}
        {field("recommendation").map((v, i) => <p key={i} className="small"><b>Recommends:</b> {v}</p>)}
        {field("note").map((v, i) => <p key={i} className="small warnish">{v}</p>)}
        {field("option").length > 0 && <p className="small muted">Its rewrites are in the takes below, marked “review”.</p>}
      </>}
    </section>
  );
}

// The takes, folded to one line each: which is in use, which are not, and
// the summary the drafter (or reviewer) wrote with each take.
function TakesCard({ s, busy, drafting, onDraft, onPick }: { s: Strip; busy: boolean; drafting: boolean; onDraft: () => void; onPick: (i: number) => void }) {
  const [open, toggle] = useFold("takes");
  const short = (tk: Take, i: number) => (tk.name || `Take ${i + 1}`).replace(/ · review: /, " · ");
  return (
    <section className="comic-card" aria-label="Takes">
      <div className="comic-take-head"><h3><button className="linkish" onClick={toggle} aria-expanded={open}>{open ? "▾" : "▸"} Takes</button></h3>
        <button className="btn take" disabled={busy} onClick={onDraft}>
          {drafting ? "Drafting and reviewing takes…" : s.takes.length ? "Draft new takes" : "Draft takes"}</button></div>
      {s.takes.length > 0 && !open && <ul className="small comic-fold-summary comic-take-summary">
        {s.takes.map((tk, i) => <li key={i} className={tk.inUse ? "on" : ""}>
          <b>{tk.inUse ? "In use" : "Not used"}:</b> {short(tk, i)}{tk.summary ? ` — ${tk.summary}` : ""}</li>)}
        {s.panels.length > 0 && !s.takes.some(tk => tk.inUse) && <li className="muted">The strip below did not come from any of these takes.</li>}
      </ul>}
      {open && <>
        {s.panels.length > 0 && <p className="small muted">Using a take replaces the strip below: its lettering and art start over.</p>}
        {s.takes.map((tk, i) => <TakeCard key={i} tk={tk} i={i} disabled={busy} onPick={() => onPick(i)} />)}
      </>}
    </section>
  );
}

function TakeCard({ tk, i, onPick, disabled }: { tk: Take; i: number; onPick: () => void; disabled: boolean }) {
  return (
    <div className="comic-take">
      <div className="comic-take-head"><b>{tk.name || `Take ${i + 1}`}{tk.inUse && <span className="comic-badge">in use</span>}</b>
        <button className="btn take" disabled={disabled || tk.inUse} onClick={onPick}>{tk.inUse ? "In use" : "Use this take"}</button></div>
      {tk.summary && <p className="small"><i>{tk.summary}</i></p>}
      <p className="small"><b>Casting:</b> {tk.casting}<br /><b>Ending:</b> {tk.ending}
        {tk.note && <><br /><b>Gives up:</b> {tk.note}</>}</p>
      <ol className="comic-take-panels">
        {tk.panels.map((p, k) => <li key={k}><i>{p.description}</i> <span className="muted">({p.cast.join(", ")})</span>
          {p.lines.map((l, m) => <div key={m} className="comic-take-line">{l.kind === "caption" || l.kind === "sfx" ? <b>{l.kind}: </b> : <b>{l.speaker}{l.kind !== "speech" ? ` (${l.kind})` : ""}: </b>}{l.text}</div>)}</li>)}
      </ol>
      <p className="small"><b>Post:</b> {tk.postText}</p>
    </div>
  );
}

// One lettered row's runs, as nested tspans: italic and bold per comicDraw
// fontFor, so the editor shows what the export draws.
function Runs({ row, kind }: { row: Row; kind: Kind }) {
  return <>{row.map((x, k) => <tspan key={k} fontStyle={x.i ? "italic" : undefined}
    fontWeight={x.b ? (kind === "caption" ? 700 : kind === "sfx" ? undefined : 800) : undefined}>{x.t}</tspan>)}</>;
}

// ------------------------------------------------------------------ the canvas

function StripCanvas({ t, s, call, reload, addJob, running, renderLabel, setNote, variants, clearVariants, fitted, clearFitted, formsByLine, onRule }: {
  t: Transport; s: Strip; call: <T>(m: string, p: Record<string, unknown>) => Promise<T | undefined>; reload: () => Promise<void> | void;
  addJob: (j: Job, panel?: number) => void; running: (k: string, panel?: number) => boolean; renderLabel: (panel: number) => string; setNote: (n: string) => void;
  variants: VariantSet | null; clearVariants: () => void; fitted: Fitted[]; clearFitted: () => void;
  formsByLine: Map<string, StripForm>; onRule: (f: StripForm, v: Verdict | null, text?: string) => Promise<void>;
}) {
  // Letter the proposed words in place of the old: a personal setting, in
  // localStorage (SHOW_PROPOSALS_KEY), not the URL.
  const [showProposals, setShowProposals] = useState(() => localStorage.getItem(SHOW_PROPOSALS_KEY) === "on");
  useEffect(() => localStorage.setItem(SHOW_PROPOSALS_KEY, showProposals ? "on" : "off"), [showProposals]);
  const [view, setView] = useState<"row" | "stack">(() => (localStorage.getItem(VIEW_KEY) as "row" | "stack") || "row");
  useEffect(() => localStorage.setItem(VIEW_KEY, view), [view]);
  const [layout, setLayout] = useState<Record<string, PanelLayout>>(s.layout.panels || {});
  // Only this page writes the layout, so it is read once per strip; a
  // reload after a text edit must not put back positions saved since.
  useEffect(() => setLayout(s.layout.panels || {}), [s.stem]);  // eslint-disable-line react-hooks/exhaustive-deps
  const [sel, setSel] = useState<Sel>(null);
  const [editing, setEditing] = useState<{ panel: number; n: number } | null>(null);
  const [undo, setUndo] = useState<Step[]>([]);
  const [redo, setRedo] = useState<Step[]>([]);
  const [areaMode, setAreaMode] = useState<number | null>(null);
  const [commentAt, setCommentAt] = useState<string | null>(null);
  const [threads, setThreads] = useState<Thread[]>([]);
  const L = { dialogue: s.series.lettering.dialogue_font, sfx: s.series.lettering.sfx_font, upper: s.series.lettering.uppercase };
  useEffect(() => { void loadFaces(L.dialogue, L.sfx); }, [L.dialogue, L.sfx]);
  const loadComments = useCallback(() => t.request<Thread[]>("comments", { stem: s.stem }).then(setThreads).catch(() => {}), [t, s.stem]);
  useEffect(() => { void loadComments(); }, [loadComments]);
  useEffect(() => {
    if (!threads.some(th => th.items.some(i => i.state === "running"))) return;
    const timer = window.setInterval(loadComments, 2000);
    return () => window.clearInterval(timer);
  }, [threads, loadComments]);

  // Unplaced balloons start over their speakers by the cast order (option c's default).
  const boxes = (p: Panel) => boxesFor(p.key ? layout[p.key] : undefined, p.lines, stagingSpots(p.cast), s.series.names);
  const record = (step: Step) => { setUndo(u => [...u, step]); setRedo([]); };
  // The layout as last set, for saves that finish after an await (a panel
  // getting its key): building on a render's stale copy dropped moves.
  const layoutRef = useRef(layout);
  layoutRef.current = layout;
  const saveLayout = async (next: Record<string, PanelLayout>) => {
    layoutRef.current = next;
    setLayout(next);
    await call("saveLayout", { layout: { panels: next } });
  };
  // Adding, deleting or re-kinding a line renumbers its panel's boxes on
  // the server (comic.renumber_layout); take that copy, so the next save
  // here does not write the old numbering back.
  const adoptLayout = async () => {
    const fresh = await call<Strip>("strip", {});
    const next = fresh?.layout.panels || {};
    layoutRef.current = next;
    setLayout(next);
  };
  // A step on one panel's boxes puts back only that panel's boxes, so it can
  // be undone on its own after changes to other panels.
  const commitPanel = (key: string, next: PanelLayout, label: string) => {
    const was = layoutRef.current[key];
    const put = (v: PanelLayout | undefined) => {
      const cur = { ...layoutRef.current };
      if (v) cur[key] = v; else delete cur[key];
      return saveLayout(cur);
    };
    void put(next);
    record({ label, panel: key, undo: () => put(was), redo: () => put(next) });
  };
  // A look at the art came back: every balloon goes over its speaker as
  // found there; sound effects stay. One step, so Undo puts them back.
  useEffect(() => {
    if (!fitted.length) return;
    clearFitted();
    const said: string[] = [];
    for (const f of fitted) {
      const p = s.panels[f.panel];
      if (!p?.key) continue;
      const placed = autoPlace(p.lines, figureSpots(f.figures), s.series.names);
      commitPanel(p.key, { balloons: placed.balloons, sfx: boxes(p).sfx }, `fit panel ${p.index + 1}'s balloons to art`);
      said.push(`panel ${p.index + 1} (found ${f.figures.map(x => x.name).join(", ") || "nobody"})`);
    }
    if (said.length) setNote(`Balloons fitted to the art: ${said.join("; ")}. Undo puts them back.`);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [fitted]);
  const setLine = async (panel: number, n: number, change: { text?: string; kind?: Kind; speaker?: string }) => {
    const ln = s.panels[panel].lines[n];
    const before = { text: ln.text, kind: ln.kind, speaker: ln.speaker };
    const run = async (v: typeof change) => {
      await call("setLine", { panel, n, ...v }); await reload();
      if (v.kind && v.kind !== ln.kind) await adoptLayout();
    };
    await run(change);
    record({ label: "edit a line", panel: s.panels[panel].key || undefined, undo: () => run(before), redo: () => run(change) });
  };
  // Panels move and go with undo; art, balloons and comments go with them
  // (comic_page.move_panel / delete_panel).
  // Anything that holds a panel by its place (a selection, a comment being
  // written, an area being marked, other ways to say a line) is let go
  // whenever panels move, and the panel buttons wait for the move to finish.
  const [moving, setMoving] = useState(false);
  // Drag a panel by its handle onto another panel's place, with pointer
  // events so mouse, pen and touch all work (the Earlier/Later buttons stay
  // for the keyboard). Not saved: a drag lasts as long as the button is held.
  // The dragged panel is held by its key, not its place, and only the
  // pointer that picked it up can move or drop it.
  const [drag, setDrag] = useState<{ key: string; pointer: number } | null>(null);
  const [dragOver, setDragOver] = useState<number | null>(null);
  const dragFrom = drag ? s.panels.findIndex(q => q.key === drag.key) : null;
  const endDrag = () => { setDrag(null); setDragOver(null); };
  const slotAt = (e: { clientX: number; clientY: number }): number | null => {
    const slot = document.elementFromPoint(e.clientX, e.clientY)?.closest<HTMLElement>("[data-slot]");
    return slot ? Number(slot.dataset.slot) : null;
  };
  const panelOp = async (fn: () => Promise<void>) => {
    setMoving(true); setSel(null); setEditing(null); setCommentAt(null); setAreaMode(null); clearVariants(); endDrag();
    try { await fn(); await reload(); void loadComments(); } finally { setMoving(false); }
  };
  const movePanel = async (panel: number, to: number) => {
    const run = (a: number, b: number) => panelOp(async () => { await call("movePanel", { panel: a, to: b }); });
    await run(panel, to);
    record({ label: "move a panel", undo: () => run(to, panel), redo: () => run(panel, to) });
  };
  // Hidden panels stay on the page, dimmed, and stay out of the export
  // (comic.shown); kept in the layout file with the panel's key.
  const hidePanel = async (panel: number, hidden: boolean) => {
    const run = (h: boolean) => panelOp(async () => { await call("hidePanel", { panel, hidden: h }); });
    await run(hidden);
    record({ label: hidden ? "hide a panel" : "show a panel", panel: s.panels[panel].key || undefined, undo: () => run(!hidden), redo: () => run(hidden) });
  };
  const deletePanel = async (panel: number) => {
    let rows: string[] = [];
    const del = () => panelOp(async () => { const r = await call<{ rows: string[] }>("deletePanel", { panel }); rows = r?.rows || []; });
    const back = () => panelOp(async () => { await call("restorePanel", { at: panel, rows }); });
    await del();
    if (rows.length) { record({ label: "delete a panel", undo: back, redo: del }); setNote(`Panel ${panel + 1} deleted. Undo puts it back.`); }
  };
  // Say a line earlier or later in its panel: the script order, which is
  // the order the voices speak and the Short shows the balloons. The
  // balloon keeps its place and tail (moveLine moves its box with it), and
  // stays selected. With undo.
  const moveLine = async (panel: number, n: number, to: number) => {
    const kind = sel?.kind || "balloon";
    const go = async (a: number, b: number) => {
      await call("moveLine", { panel, n: a, to: b }); await reload(); await adoptLayout();
      setSel({ panel, kind, n: b });
    };
    setEditing(null); await go(n, to);
    record({ label: to < n ? "say a line earlier" : "say a line later", panel: s.panels[panel].key || undefined, undo: () => go(to, n), redo: () => go(n, to) });
  };
  // Delete a line (its balloon goes with it) with undo: from the balloon's
  // tools, its × on the picture, or the Delete key.
  const deleteLine = async (panel: number, n: number) => {
    const ln = s.panels[panel]?.lines[n]; if (!ln) return;
    let boxes: unknown = null;
    const del = async () => {
      const r = await call<{ boxes: unknown }>("deleteLine", { panel, n: ln.n });
      boxes = r?.boxes || null; await reload(); await adoptLayout();
    };
    // Back where it was, with the boxes it had.
    const back = async () => {
      await call("addLine", { panel, at: ln.n, boxes, kind: ln.kind, speaker: ln.speaker, text: ln.text });
      await reload(); await adoptLayout();
    };
    setSel(null); setEditing(null); await del();
    record({ label: "delete a line", panel: s.panels[panel].key || undefined, undo: back, redo: del });
  };
  // Double-click on the picture: a new speech balloon there, open for typing.
  // One add at a time: a second double-click while the first is still
  // being written would take the same line number.
  const adding = useRef(false);
  const addBalloonAt = async (panel: number, pt: { x: number; y: number }) => {
    const p = s.panels[panel]; if (!p || adding.current) return;
    adding.current = true;
    try { await addBalloon(panel, p, pt); } finally { adding.current = false; }
  };
  const addBalloon = async (panel: number, p: Panel, pt: { x: number; y: number }) => {
    const key = p.key || (await call<{ key: string }>("keyPanel", { panel }))?.key;
    if (!key) return;
    const w = 0.4, h = 0.14;
    const x = Math.max(0.01, Math.min(0.99 - w, pt.x - w / 2)), y = Math.max(0.01, Math.min(0.99 - h, pt.y - h / 2));
    const boxes = { balloons: { x, y, w, h, tx: x + w / 2, ty: Math.min(0.95, y + h + 0.15) } };
    const ln = { kind: "speech" as Kind, speaker: (p.cast[0] || "").toUpperCase(), text: "…" };
    const at = p.lines.length;
    const add = async () => {
      const r = await call<{ n: number }>("addLine", { panel, at, boxes, ...ln }); await reload(); await adoptLayout();
      return r;
    };
    const first = await add();
    if (!first) return;  // not added: nothing to undo, nothing to type into
    const n = first.n;
    const del = async () => { await call("deleteLine", { panel, n }); setSel(null); setEditing(null); await reload(); await adoptLayout(); };
    record({ label: "add a balloon", panel: key, undo: del, redo: async () => { await add(); } });
    setSel({ panel, kind: "balloon", n }); setEditing({ panel, n });
  };
  // Where a balloon's tail leaves it: left, middle or right.
  const setTailBase = async (panel: number, n: number, tb: number) => {
    const p = s.panels[panel]; if (!p) return;
    const cur = boxes(p);  // the boxes on screen, auto-placed ones included
    let key = p.key;
    // A panel gets its name the first time its boxes are saved, as a drag does.
    if (!key) { key = (await call<{ key: string }>("keyPanel", { panel }))?.key || null; if (!key) return; await reload(); }
    commitPanel(key, { ...cur, balloons: cur.balloons.map(b => b.n === n ? { ...b, tb } : b) }, "move a tail");
  };
  const doUndo = async () => { const step = undo[undo.length - 1]; if (!step) return; setUndo(u => u.slice(0, -1)); await step.undo(); setRedo(r => [...r, step]); };
  // Undo the last change to one panel, leaving later changes to other
  // panels alone. It reaches back only to the last change to the strip as a
  // whole (a panel moved or deleted), which renumbers the panels the steps
  // before it were made against. The step goes on the Redo list.
  const panelStep = (key: string | null): number => {
    if (!key) return -1;
    for (let i = undo.length - 1; i >= 0; i--) {
      if (!undo[i].panel) return -1;
      if (undo[i].panel === key) return i;
    }
    return -1;
  };
  const undoPanel = async (key: string | null) => {
    const i = panelStep(key); if (i < 0) return;
    const step = undo[i];
    setUndo(u => u.filter((_, k) => k !== i)); await step.undo(); setRedo(r => [...r, step]);
  };
  const doRedo = async () => { const step = redo[redo.length - 1]; if (!step) return; setRedo(r => r.slice(0, -1)); await step.redo(); setUndo(u => [...u, step]); };
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if ((e.target as HTMLElement)?.closest?.("input,textarea,select,.comic-proposal")) return;
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "z") { e.preventDefault(); void (e.shiftKey ? doRedo() : doUndo()); }
      if ((e.key === "Delete" || e.key === "Backspace") && sel && !editing && !moving) { e.preventDefault(); void deleteLine(sel.panel, sel.n); }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  });

  const selectedLine = sel ? s.panels[sel.panel]?.lines[sel.n] : null;
  const finalChecks = async () => { const f = await call<Finding[]>("check", { final: true }); return f || []; };

  return (
    <>
      <div className="comic-toolbar" role="toolbar" aria-label="Strip tools">
        <div className="seg" role="group" aria-label="View">
          <button className={view === "row" ? "on" : ""} aria-pressed={view === "row"} onClick={() => setView("row")}>Row</button>
          <button className={view === "stack" ? "on" : ""} aria-pressed={view === "stack"} onClick={() => setView("stack")}>Stack</button>
        </div>
        <button className="btn" disabled={!undo.length || moving} onClick={doUndo} title={undo.length ? `Undo ${undo[undo.length - 1].label}` : ""}>Undo</button>
        <button className="btn" disabled={!redo.length || moving} onClick={doRedo} title={redo.length ? `Redo ${redo[redo.length - 1].label}` : ""}>Redo</button>
        {formsByLine.size > 0 && <button className={`btn${showProposals ? " on" : ""}`} aria-pressed={showProposals} onClick={() => setShowProposals(v => !v)}
          title="Letter each proposal's words in its balloon in place of the old ones">{showProposals ? "Showing proposals" : "Show proposals"}</button>}
        <ExportButton t={t} s={s} L={L} boxes={boxes} finalChecks={finalChecks} reload={reload} setNote={setNote} />
      </div>
      {s.checks.length > 0 && <ul className="comic-checks" aria-label="Checks">
        {s.checks.map((f, i) => <li key={i} className={f.level}><b>{f.level === "stop" ? "Stops export" : "Check"}</b> · {f.where}: {f.text}</li>)}
      </ul>}
      {areaMode != null && <div className="status">Drag on panel {areaMode + 1} to mark the area for your comment. <button className="linkish" onClick={() => setAreaMode(null)}>cancel</button></div>}
      <div className={`comic-strip ${view}`}>
        {s.panels.map(p => (
          <div key={p.key || `at-${p.index}`} data-slot={p.index} id={`comic-panel-${p.index}`}
            className={`comic-panel-slot${p.hidden ? " is-hidden" : ""}${dragFrom === p.index ? " dragging" : ""}${dragOver === p.index && dragFrom !== null && dragFrom >= 0 && dragFrom !== p.index ? " drop-target" : ""}`}>
          <div className="comic-panel-bar">
          <div className={`comic-panel-handle${moving ? " busy" : ""}`} title="Drag to move this panel"
            onPointerDown={(e) => {
              if (moving || drag || !p.key || s.panels.length < 2 || e.button !== 0) return;
              e.preventDefault(); e.currentTarget.setPointerCapture(e.pointerId);
              setDrag({ key: p.key, pointer: e.pointerId }); setDragOver(p.index);
            }}
            onPointerMove={(e) => { if (drag?.pointer === e.pointerId) { const to = slotAt(e); if (to !== null) setDragOver(to); } }}
            // The drop target is read where the pointer is let go: a quick
            // drag can end before the last move has re-rendered.
            onPointerUp={(e) => {
              if (drag?.pointer !== e.pointerId) return;
              const from = dragFrom, to = slotAt(e); endDrag();
              if (!moving && from !== null && from >= 0 && to !== null && from !== to) void movePanel(from, to);
            }}
            onPointerCancel={(e) => { if (drag?.pointer === e.pointerId) endDrag(); }}>
            <span aria-hidden="true">⠿</span> Panel {p.index + 1}{p.hidden ? " · not exported" : ""}
          </div>
          <button className="linkish" onClick={() => jumpTo(`comic-tools-${p.index}`)} aria-label={`Go to panel ${p.index + 1}'s details`}>Details ↓</button>
          <button className="linkish comic-hide-toggle" disabled={moving} aria-pressed={p.hidden}
            aria-label={p.hidden ? `Show panel ${p.index + 1} in the export` : `Hide panel ${p.index + 1} from the export`}
            onClick={() => void hidePanel(p.index, !p.hidden)}>{p.hidden ? "Show" : "Hide"}</button>
          <button className="linkish" disabled={moving || panelStep(p.key) < 0} onClick={() => void undoPanel(p.key)}
            title={panelStep(p.key) >= 0 ? `Undo ${undo[panelStep(p.key)].label} in this panel` : "Nothing to undo in this panel"}
            aria-label={`Undo the last change to panel ${p.index + 1}`}>↶</button>
          </div>
          <PanelView key={p.index} p={p} L={L} layout={boxes(p)} sel={sel} setSel={setSel}
            editing={editing} setEditing={setEditing} areaMode={areaMode === p.index}
            pins={threads.filter(th => !th.dismissed && th.anchor.split(":")[1] === String(p.index))}
            onArea={(a) => { setAreaMode(null); setCommentAt(`area:${p.index}:${a.map(v => v.toFixed(3)).join(",")}`); }}
            onMoved={async (next) => {
              let key = p.key;
              if (!key) { key = (await call<{ key: string }>("keyPanel", { panel: p.index }))?.key || null; if (!key) return; await reload(); }
              commitPanel(key, next, "move a box");
            }}
            onText={(n, text) => setLine(p.index, n, { text })}
            onAddAt={(pt) => void addBalloonAt(p.index, pt)} onDeleteLine={(n) => void deleteLine(p.index, n)}
            onKind={(n, kind) => void setLine(p.index, n, { kind })} onOrder={(n, to) => void moveLine(p.index, n, to)}
            undoLabel={panelStep(p.key) >= 0 ? undo[panelStep(p.key)].label : null} onUndo={() => void undoPanel(p.key)}
            formFor={(n) => formsByLine.get(formKey(p.key, n))} showProposals={showProposals} onRule={onRule} />
          </div>
        ))}
      </div>
      <CopyScript s={s} />
      {sel && selectedLine && <BalloonTools key={`${sel.panel}-${sel.n}`} line={selectedLine} panel={s.panels[sel.panel]}
        onChange={(c) => setLine(sel.panel, sel.n, c)}
        asking={running("variants")}
        variants={variants && variants.panel === sel.panel && variants.n === sel.n && variants.line === selectedLine.text ? variants.variants : null}
        onAsk={async () => { clearVariants(); const j = await call<Job>("variants", { panel: sel.panel, n: sel.n }); if (j) addJob(j); }}
        onDelete={() => void deleteLine(sel.panel, sel.n)}
        onOrder={(to) => void moveLine(sel.panel, sel.n, to)}
        tailBase={sel.kind === "balloon" ? (boxes(s.panels[sel.panel]).balloons.find(b => b.n === sel.n)?.tb ?? 0.5) : null}
        onTailBase={(tb) => void setTailBase(sel.panel, sel.n, tb)}
        onComment={() => setCommentAt(`line:${sel.panel}:${sel.n}`)}
        onReset={() => {
          const p = s.panels[sel.panel]; if (!p.key) return;
          const cur = layoutRef.current[p.key]; if (!cur) return;
          const strip = (list: Box[]) => list.filter(b => b.n !== sel.n);
          commitPanel(p.key, { balloons: strip(cur.balloons || []), sfx: strip(cur.sfx || []) }, "reset a box");
        }} />}
      {commentAt && <CommentForm anchor={commentAt} onCancel={() => setCommentAt(null)} onSend={async (text) => {
        const r = await call<Job>("comment", { anchor: commentAt, text }); setCommentAt(null); if (r) void loadComments();
      }} />}
      {/* Keyed by the panel's name (every panel has one once a take is picked), so a card's drafts stay with its panel when panels move. */}
      {s.panels.map(p => <PanelTools key={p.key || `at-${p.index}`} p={p} s={s} call={call} reload={reload} addJob={addJob} rendering={running("render", p.index)} renderLabel={renderLabel(p.index)} fitting={running("fit", p.index)}
        moving={moving} onMove={(to) => movePanel(p.index, to)} onDelete={() => deletePanel(p.index)}
        onComment={() => setCommentAt(`panel:${p.index}`)} onArea={() => setAreaMode(p.index)}
        onAdded={(ln, n) => record({ label: "add a line", panel: p.key || undefined,
          undo: async () => { await call("deleteLine", { panel: p.index, n }); await reload(); await adoptLayout(); },
          redo: async () => { await call("addLine", { panel: p.index, at: n, ...ln }); await reload(); await adoptLayout(); } })} />)}
      <Comments t={t} threads={threads} reload={loadComments} after={reload} addJob={addJob} s={s} />
      <PostBox s={s} call={call} reload={reload} />
    </>
  );
}

// In-page jumps between a panel in the strip and its details below. A
// scroll, not the URL: the hash already names the strip being viewed.
function jumpTo(id: string) {
  const el = document.getElementById(id);
  if (!el) return;
  // Below whatever is pinned to the top (the header, the strip toolbar).
  const pinned = [...document.querySelectorAll<HTMLElement>("header, .comic-toolbar")]
    .filter(x => ["sticky", "fixed"].includes(getComputedStyle(x).position))
    // Where each sits once pinned: its sticky top plus its height.
    .reduce((m, x) => Math.max(m, (parseFloat(getComputedStyle(x).top) || 0) + x.offsetHeight), 0);
  window.scrollTo({ top: window.scrollY + el.getBoundingClientRect().top - pinned - 8, behavior: "smooth" });
  el.classList.add("flash");
  window.setTimeout(() => el.classList.remove("flash"), 1200);
}

function svgPoint(svg: SVGSVGElement, e: { clientX: number; clientY: number }): { x: number; y: number } {
  const r = svg.getBoundingClientRect();
  return { x: (e.clientX - r.left) / r.width, y: (e.clientY - r.top) / r.height };
}

function PanelView({ p, L, layout, sel, setSel, editing, setEditing, onMoved, onText, areaMode, onArea, pins, onAddAt, onDeleteLine, onKind, onOrder, undoLabel, onUndo, formFor, showProposals, onRule }: {
  p: Panel; L: { dialogue: string; sfx: string; upper: boolean }; layout: PanelLayout; sel: Sel; setSel: (s: Sel) => void;
  editing: { panel: number; n: number } | null; setEditing: React.Dispatch<React.SetStateAction<{ panel: number; n: number } | null>>;
  onMoved: (l: PanelLayout) => void; onText: (n: number, text: string) => void; areaMode: boolean; onArea: (a: number[]) => void; pins: Thread[];
  onAddAt: (pt: { x: number; y: number }) => void; onDeleteLine: (n: number) => void;
  onKind: (n: number, kind: Kind) => void; onOrder: (n: number, to: number) => void;
  undoLabel: string | null; onUndo: () => void;
  formFor: (n: number) => StripForm | undefined; showProposals: boolean; onRule: (f: StripForm, v: Verdict | null, text?: string) => Promise<void>;
}) {
  const svg = useRef<SVGSVGElement>(null);
  // The balloon menu: double-click, right-click, or a long press on a phone.
  const [menu, setMenu] = useState<{ target: "balloon" | "sfx"; n: number; x: number; y: number } | null>(null);
  // A finger on a balloon that is not selected yet may be scrolling past:
  // it selects the balloon only when lifted without the page moving (a
  // scroll ends in pointercancel instead), and opens the menu when held.
  const tap = useRef<{ id: number; target: "balloon" | "sfx"; n: number; x: number; y: number; timer: number } | null>(null);
  const hold = (target: "balloon" | "sfx", n: number, x: number, y: number) =>
    window.setTimeout(() => { tap.current = null; setDrag(null); setLive(null); setSel({ panel: p.index, kind: target, n }); setMenu({ target, n, x, y }); }, 550);
  const dropTap = () => { if (tap.current) window.clearTimeout(tap.current.timer); tap.current = null; };
  const [drag, setDrag] = useState<Drag>(null);
  const [live, setLive] = useState<PanelLayout | null>(null);
  const [area, setArea] = useState<{ x0: number; y0: number; x1: number; y1: number } | null>(null);
  const shown = live || layout;
  const byN = new Map(p.lines.map(l => [l.n, l]));
  const start = (e: React.PointerEvent, target: "balloon" | "sfx", n: number, mode: NonNullable<Drag>["mode"]) => {
    if (areaMode) return;
    e.stopPropagation();
    const pt = svgPoint(svg.current!, e);
    setMenu(null); dropTap();
    const chosen = sel?.panel === p.index && sel.kind === target && sel.n === n;
    if (e.pointerType === "touch" && !chosen) {
      tap.current = { id: e.pointerId, target, n, x: pt.x, y: pt.y, timer: hold(target, n, pt.x, pt.y) };
      return;
    }
    e.preventDefault();
    if (e.pointerType === "touch") tap.current = { id: e.pointerId, target, n, x: pt.x, y: pt.y, timer: hold(target, n, pt.x, pt.y) };
    const box = (target === "sfx" ? layout.sfx : layout.balloons).find(b => b.n === n)!;
    setSel({ panel: p.index, kind: target, n });
    setDrag({ panel: p.index, target, n, mode, x0: pt.x, y0: pt.y, box: { ...box } });
    (e.target as Element).setPointerCapture?.(e.pointerId);
  };
  const move = (e: React.PointerEvent) => {
    const pt = svgPoint(svg.current!, e);
    if (area) { setArea({ ...area, x1: pt.x, y1: pt.y }); return; }
    if (tap.current && Math.hypot(pt.x - tap.current.x, pt.y - tap.current.y) > 0.012) dropTap();
    if (!drag) return;
    const dx = pt.x - drag.x0, dy = pt.y - drag.y0, b = { ...drag.box };
    if (drag.mode === "move") { b.x += dx; b.y += dy; if (b.tx != null) { b.tx += dx; b.ty! += dy; } if (b.j) b.j = { ...b.j, x: b.j.x + dx, y: b.j.y + dy }; }
    // The second oval of a joined balloon moves and sizes on its own.
    if (drag.mode === "move2" && b.j) b.j = { ...b.j, x: Math.max(-0.2, Math.min(1.2, b.j.x + dx)), y: Math.max(-0.2, Math.min(1.2, b.j.y + dy)) };
    if (drag.mode === "size2" && b.j) b.j = { ...b.j, w: Math.max(0.08, b.j.w + dx), h: Math.max(0.05, b.j.h + dy) };
    if (drag.mode === "size") { b.w = Math.max(0.08, b.w + dx); b.h = Math.max(0.05, b.h + dy); }
    if (drag.mode === "tail") { b.tx = pt.x; b.ty = pt.y; }
    if (drag.mode === "base") { b.tb = Math.round(Math.max(0.1, Math.min(0.9, (pt.x - b.x) / b.w)) * 100) / 100; }
    if (drag.mode === "rotate") { b.rot = Math.round((Math.atan2(pt.y - (b.y + b.h / 2), pt.x - (b.x + b.w / 2)) * 180) / Math.PI + 90); }
    const clamp = (v: number) => Math.max(-0.2, Math.min(1.2, v));
    b.x = clamp(b.x); b.y = clamp(b.y); if (b.tx != null) { b.tx = clamp(b.tx); b.ty = clamp(b.ty!); }
    const list = (drag.target === "sfx" ? layout.sfx : layout.balloons).map(x => x.n === drag.n ? b : x);
    setLive(drag.target === "sfx" ? { ...layout, sfx: list } : { ...layout, balloons: list });
  };
  const end = (e?: React.PointerEvent) => {
    const t = tap.current;
    if (t && e?.type === "pointerup" && e.pointerId === t.id) { dropTap(); setSel({ panel: p.index, kind: t.target, n: t.n }); }
    else if (e?.type !== "pointerleave") dropTap();
    if (area) {
      const x = Math.min(area.x0, area.x1), y = Math.min(area.y0, area.y1), w = Math.abs(area.x1 - area.x0), h = Math.abs(area.y1 - area.y0);
      setArea(null); if (w > 0.02 && h > 0.02) onArea([x, y, w, h]); return;
    }
    if (drag && live) onMoved(live);
    setDrag(null); setLive(null);
  };
  const ed = editing && editing.panel === p.index ? editing : null;
  const edBox = ed ? (shown.balloons.find(b => b.n === ed.n) || shown.sfx.find(b => b.n === ed.n)) : null;
  return (
    <div className="comic-panel" data-panel={p.index}>
      <svg ref={svg} viewBox={`0 0 ${S} ${S}`} role="img" aria-label={`Panel ${p.index + 1}: ${p.description}`}
        onPointerMove={move} onPointerUp={end} onPointerLeave={end} onPointerCancel={end}
        onPointerDown={(e) => { if (areaMode) { const pt = svgPoint(svg.current!, e); setArea({ x0: pt.x, y0: pt.y, x1: pt.x, y1: pt.y }); } else setSel(null); }}
        onDoubleClick={(e) => { if (!areaMode && !(e.target as Element).closest(".balloon,.sfx")) onAddAt(svgPoint(svg.current!, e)); }}
        className={areaMode ? "marking" : ""}>
        <rect width={S} height={S} fill="#fff" />
        {p.artUrl ? <image href={p.artUrl} width={S} height={S} preserveAspectRatio="xMidYMid slice" />
          : <text x={S / 2} y={S / 2} textAnchor="middle" fontSize="40" fill="#999">No art yet: render this panel below</text>}
        {shown.balloons.map(b => {
          const said = byN.get(b.n); if (!said) return null;
          // A line with a form is marked; with Show proposals on, it is
          // lettered with the words it would have, by the same fit.
          // A form whose speaker is not this line's is left off it (the
          // lines moved since the forms were read).
          const found = formFor(b.n);
          const form = found && (!found.speaker || !said.speaker || found.speaker.toUpperCase() === said.speaker.toUpperCase()) ? found : undefined;
          const proposed = form && showProposals && form.ruling?.verdict !== "decline" ? proposedLine(said.text, form) : null;
          const ln = proposed != null ? { ...said, text: proposed } : said;
          const tl = tail(ln.kind, b); const parts = fitParts(ln, b, L.dialogue, L.sfx, L.upper);
          const on = sel?.panel === p.index && sel.kind === "balloon" && sel.n === b.n;
          const cx = (b.x + b.w / 2) * S, cy = (b.y + b.h / 2) * S;
          return <g key={`b${b.n}`} className={`balloon ${on ? "on" : ""}${form ? ` has-form ${form.ruling ? `ruled-${form.ruling.verdict}` : "unruled"}` : ""}`} data-n={b.n}
            onPointerDown={e => start(e, "balloon", b.n, "move")}
            onDoubleClick={e => { const pt = svgPoint(svg.current!, e); setMenu({ target: "balloon", n: b.n, x: pt.x, y: pt.y }); }}
            onContextMenu={e => { e.preventDefault(); const pt = svgPoint(svg.current!, e); setSel({ panel: p.index, kind: "balloon", n: b.n }); setMenu({ target: "balloon", n: b.n, x: pt.x, y: pt.y }); }}>
            {tl.wedge && <path d={tl.wedge} fill="#fff" stroke="#000" strokeWidth={5} strokeDasharray={ln.kind === "whisper" ? "14 10" : undefined} />}
            {tl.dots?.map((d, i) => <circle key={i} cx={d.x} cy={d.y} r={d.r} fill="#fff" stroke="#000" strokeWidth={5} />)}
            {b.j && <path d={neck(b, b.j)} fill="#fff" stroke="#000" strokeWidth={5} strokeDasharray={ln.kind === "whisper" ? "14 10" : undefined} />}
            <path d={outline(ln.kind, b)} fill="#fff" stroke="#000" strokeWidth={5} strokeDasharray={ln.kind === "whisper" ? "14 10" : undefined} />
            {b.j && <path d={outline(ln.kind, { ...b.j, n: b.n })} fill="#fff" stroke="#000" strokeWidth={5} strokeDasharray={ln.kind === "whisper" ? "14 10" : undefined}
              onPointerDown={e => start(e, "balloon", b.n, "move2")} />}
            {tl.wedge && <path d={tl.wedge} fill="#fff" />}
            {b.j && <path d={neck(b, b.j)} fill="#fff" pointerEvents="none" />}
            {parts.map((f, k) => {
              const px = (f.box.x + f.box.w / 2) * S, py = (f.box.y + f.box.h / 2) * S;
              return <text key={k} textAnchor="middle" dominantBaseline="middle" style={{ font: fontFor(ln.kind, f.size, L.dialogue, L.sfx) }}
                onPointerDown={k ? e => start(e, "balloon", b.n, "move2") : undefined}>
                {f.lines.map((r, i) => <tspan key={i} x={px} y={py + (i - (f.lines.length - 1) / 2) * f.size * 1.12}><Runs row={r} kind={ln.kind} /></tspan>)}
              </text>;
            })}
            {on && <>
              <rect x={b.x * S} y={b.y * S} width={b.w * S} height={b.h * S} fill="none" stroke="var(--focus)" strokeWidth={3} strokeDasharray="8 6" pointerEvents="none" />
              <rect className="handle" x={(b.x + b.w) * S - 14} y={(b.y + b.h) * S - 14} width={28} height={28} onPointerDown={e => start(e, "balloon", b.n, "size")} aria-label="Resize" />
              {b.j && <>
                <rect x={b.j.x * S} y={b.j.y * S} width={b.j.w * S} height={b.j.h * S} fill="none" stroke="var(--focus)" strokeWidth={3} strokeDasharray="8 6" pointerEvents="none" />
                <rect className="handle" x={(b.j.x + b.j.w) * S - 14} y={(b.j.y + b.j.h) * S - 14} width={28} height={28} onPointerDown={e => start(e, "balloon", b.n, "size2")} aria-label="Resize the second balloon" />
              </>}
              {b.tx != null && <circle className="handle" cx={b.tx * S} cy={b.ty! * S} r={16} onPointerDown={e => start(e, "balloon", b.n, "tail")} aria-label="Tail" />}
              {b.tx != null && ln.kind !== "caption" && <rect className="handle base" x={tailBase(b).x * S - 12} y={tailBase(b).y * S - 12} width={24} height={24} transform={`rotate(45 ${tailBase(b).x * S} ${tailBase(b).y * S})`}
                onPointerDown={e => start(e, "balloon", b.n, "base")} aria-label="Where the tail leaves the balloon"><title>Drag sideways: where the tail leaves the balloon</title></rect>}
              <DeleteHandle x={(b.x + b.w) * S} y={b.y * S} onDelete={() => onDeleteLine(b.n)} />
            </>}
            {form && <FormMark x={b.x * S + 4} y={(b.y + b.h) * S - 4} f={form} shown={proposed != null} />}
          </g>;
        })}
        {shown.sfx.map(b => {
          const ln = byN.get(b.n); if (!ln) return null;
          const f = fit(ln, b, L.dialogue, L.sfx, true);
          const on = sel?.panel === p.index && sel.kind === "sfx" && sel.n === b.n;
          const cx = (b.x + b.w / 2) * S, cy = (b.y + b.h / 2) * S;
          return <g key={`s${b.n}`} className={`sfx ${on ? "on" : ""}`} data-n={b.n} transform={`rotate(${b.rot || 0} ${cx} ${cy})`}
            onPointerDown={e => start(e, "sfx", b.n, "move")}
            onDoubleClick={e => { const pt = svgPoint(svg.current!, e); setMenu({ target: "sfx", n: b.n, x: pt.x, y: pt.y }); }}
            onContextMenu={e => { e.preventDefault(); const pt = svgPoint(svg.current!, e); setSel({ panel: p.index, kind: "sfx", n: b.n }); setMenu({ target: "sfx", n: b.n, x: pt.x, y: pt.y }); }}>
            <rect x={b.x * S} y={b.y * S} width={b.w * S} height={b.h * S} fill="transparent" />
            <text textAnchor="middle" dominantBaseline="middle" style={{ font: fontFor("sfx", f.size, L.dialogue, L.sfx) }}
              stroke="#fff" strokeWidth={f.size * 0.16} strokeLinejoin="round" paintOrder="stroke" fill="#000">
              {f.lines.map((r, i) => <tspan key={i} x={cx} y={cy + (i - (f.lines.length - 1) / 2) * f.size}><Runs row={r} kind="sfx" /></tspan>)}
            </text>
            {on && <>
              <rect x={b.x * S} y={b.y * S} width={b.w * S} height={b.h * S} fill="none" stroke="var(--focus)" strokeWidth={3} strokeDasharray="8 6" pointerEvents="none" />
              <rect className="handle" x={(b.x + b.w) * S - 14} y={(b.y + b.h) * S - 14} width={28} height={28} onPointerDown={e => start(e, "sfx", b.n, "size")} aria-label="Resize" />
              <circle className="handle" cx={cx} cy={b.y * S - 40} r={16} onPointerDown={e => start(e, "sfx", b.n, "rotate")} aria-label="Rotate" />
              <DeleteHandle x={(b.x + b.w) * S} y={b.y * S} onDelete={() => onDeleteLine(b.n)} />
            </>}
          </g>;
        })}
        {/* The order lines are spoken in, on the page only (never exported):
            a panel with two or more balloons numbers them. */}
        {shown.balloons.filter(b => byN.has(b.n)).length > 1 && shown.balloons.map(b => {
          const ln = byN.get(b.n); if (!ln) return null;
          const order = p.lines.filter(l => l.kind !== "sfx").findIndex(l => l.n === b.n) + 1;
          return <g key={`o${b.n}`} className="comic-order" pointerEvents="none" aria-label={`said ${order}`}>
            <circle cx={b.x * S + 22} cy={b.y * S + 22} r={22} fill="var(--focus)" stroke="#fff" strokeWidth={4} />
            <text x={b.x * S + 22} y={b.y * S + 23} textAnchor="middle" dominantBaseline="middle" fill="#fff" fontSize={28} fontWeight={700}>{order}</text>
          </g>;
        })}
        {pins.map((th, i) => {
          const a = th.anchor.split(":");
          if (a[0] === "area") { const [x, y, w, h] = a[2].split(",").map(Number); return <rect key={th.thread} x={x * S} y={y * S} width={w * S} height={h * S} fill="rgba(244,196,48,.18)" stroke="#f4c430" strokeWidth={4} pointerEvents="none" />; }
          return <circle key={th.thread} cx={S - 30 - i * 44} cy={30} r={16} fill="#f4c430" stroke="#000" strokeWidth={3} pointerEvents="none" />;
        })}
        {area && <rect x={Math.min(area.x0, area.x1) * S} y={Math.min(area.y0, area.y1) * S} width={Math.abs(area.x1 - area.x0) * S} height={Math.abs(area.y1 - area.y0) * S} fill="rgba(123,79,176,.15)" stroke="var(--focus)" strokeWidth={4} />}
      </svg>
      {/* One editor per balloon (the key): double-clicking another balloon
          while one is open closes the first, saving its words to its own
          line, and opens a fresh editor with the second balloon's words. */}
      {ed && edBox && <InlineEditor key={`${p.index}-${ed.n}`} box={edBox} text={byN.get(ed.n)?.text || ""} onDone={(text) => {
        const n = ed.n;
        setEditing(e => e && e.panel === p.index && e.n === n ? null : e);
        if (text != null && text !== byN.get(n)?.text) onText(n, text);
      }} />}
      {menu && byN.get(menu.n) && <BalloonMenu at={menu} line={byN.get(menu.n)!} count={p.lines.length} onClose={() => setMenu(null)}
        undoLabel={undoLabel} onUndo={() => { setMenu(null); onUndo(); }}
        onEdit={() => { setMenu(null); setEditing({ panel: p.index, n: menu.n }); }}
        onKind={(k) => { setMenu(null); onKind(menu.n, k); }}
        onOrder={(to) => { setMenu(null); onOrder(menu.n, to); }}
        onDelete={() => { setMenu(null); onDeleteLine(menu.n); }}
        form={formFor(menu.n)} onRule={(v, text) => { const f = formFor(menu.n); return f ? onRule(f, v, text) : Promise.resolve(); }} />}
    </div>
  );
}

// What can be done to one balloon, by the balloon: its words, its type, its
// place in the speaking order, delete. Closes on Escape or a click elsewhere.
function BalloonMenu({ at, line, count, onClose, onEdit, onKind, onOrder, onDelete, undoLabel, onUndo, form, onRule }: {
  at: { target: "balloon" | "sfx"; x: number; y: number }; line: Line; count: number; onClose: () => void;
  undoLabel: string | null; onUndo: () => void;
  form?: StripForm; onRule: (v: Verdict | null, text?: string) => Promise<void>;
  onEdit: () => void; onKind: (k: Kind) => void; onOrder: (to: number) => void; onDelete: () => void;
}) {
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const away = (e: PointerEvent) => { if (!ref.current?.contains(e.target as Node)) onClose(); };
    const key = (e: KeyboardEvent) => { if (e.key === "Escape") onClose(); };
    document.addEventListener("pointerdown", away, true); document.addEventListener("keydown", key);
    return () => { document.removeEventListener("pointerdown", away, true); document.removeEventListener("keydown", key); };
  }, [onClose]);
  const left = `${Math.min(Math.max(at.x, 0), 0.55) * 100}%`, top = `${Math.min(Math.max(at.y, 0), 0.45) * 100}%`;
  return <div ref={ref} className="comic-menu" role="menu" style={{ left, top }} onPointerDown={e => e.stopPropagation()}>
    {form && <ProposalMenu f={form} onRule={onRule} />}
    <button role="menuitem" disabled={!undoLabel} onClick={onUndo}>↶ Undo {undoLabel ? `“${undoLabel}” in this panel` : "(nothing in this panel)"}</button>
    <button role="menuitem" onClick={onEdit}>Edit the words</button>
    {at.target === "balloon" && <>
      <div className="comic-menu-label">Type</div>
      <div className="comic-menu-kinds">
        {KINDS.filter(k => k !== "sfx").map(k => <button key={k} role="menuitemradio" aria-checked={line.kind === k}
          className={line.kind === k ? "on" : ""} onClick={() => line.kind !== k && onKind(k)}>{k}</button>)}
      </div>
    </>}
    {count > 1 && <>
      <button role="menuitem" disabled={line.n === 0} onClick={() => onOrder(line.n - 1)}>↑ Say earlier</button>
      <button role="menuitem" disabled={line.n === count - 1} onClick={() => onOrder(line.n + 1)}>↓ Say later</button>
    </>}
    <button role="menuitem" className="danger" onClick={onDelete}>Delete the line</button>
  </div>;
}

// The mark on a balloon whose line has a merge form: a pen while unruled,
// then a tick (accepted or edited) or a cross (declined). Ringed while the
// balloon shows the proposed words. Drawn on the page only, never exported.
function FormMark({ x, y, f, shown }: { x: number; y: number; f: StripForm; shown: boolean }) {
  const v = f.ruling?.verdict;
  const glyph = !v ? "✎" : v === "decline" ? "✕" : "✓";
  const r = 22, cx = x + r, cy = y - r;
  return <g className={`comic-form-mark ${v ? `ruled-${v}` : "unruled"}`} pointerEvents="none" aria-label={`proposal ${v ? RULING_WORDS[v] : "waiting"}`}>
    <title>{v ? `Proposal ${RULING_WORDS[v]}` : "Proposal waiting"}: {f.new}</title>
    {shown && <circle cx={cx} cy={cy} r={r + 7} fill="none" strokeWidth={4} className="ring" />}
    <circle cx={cx} cy={cy} r={r} strokeWidth={4} stroke="#fff" />
    <text x={cx} y={cy + 1} textAnchor="middle" dominantBaseline="middle" fill="#fff" fontSize={26} fontWeight={700}>{glyph}</text>
  </g>;
}

// The × on a selected balloon or sound effect: deletes its line, with undo.
function DeleteHandle({ x, y, onDelete }: { x: number; y: number; onDelete: () => void }) {
  return <g className="delete-handle" role="button" aria-label="Delete this line"
    onPointerDown={e => { e.stopPropagation(); e.preventDefault(); }} onClick={e => { e.stopPropagation(); onDelete(); }}>
    <title>Delete this line (Delete key; Undo puts it back)</title>
    <circle cx={x} cy={y} r={22} />
    <path d={`M${x - 9},${y - 9}L${x + 9},${y + 9}M${x + 9},${y - 9}L${x - 9},${y + 9}`} />
  </g>;
}

function InlineEditor({ box, text, onDone }: { box: Box; text: string; onDone: (t: string | null) => void }) {
  const [v, setV] = useState(text);
  const ref = useRef<HTMLTextAreaElement>(null);
  // Escape unmounts the editor, and the blur that follows must not save:
  // the first finish wins.
  const over = useRef(false);
  const finish = (t: string | null) => { if (over.current) return; over.current = true; onDone(t); };
  // Closed without Enter, Escape or a blur (another balloon double-clicked,
  // whose pointer-down keeps the focus here): the words typed still save.
  const latest = useRef({ v, finish }); latest.current = { v, finish };
  useEffect(() => { ref.current?.focus(); ref.current?.select(); return () => latest.current.finish(latest.current.v); }, []);
  return <textarea ref={ref} className="comic-inline" aria-label="Balloon text" value={v}
    style={{ left: `${box.x * 100}%`, top: `${box.y * 100}%`, width: `${box.w * 100}%`, height: `${Math.max(box.h, 0.12) * 100}%` }}
    onChange={e => setV(e.target.value)} onBlur={() => finish(v)}
    onKeyDown={e => { if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); finish(v); } if (e.key === "Escape") finish(null); }} />;
}

function BalloonTools({ line, panel, onChange, onDelete, onOrder, onComment, onReset, onAsk, asking, variants, tailBase, onTailBase }: {
  line: Line; panel: Panel; onChange: (c: { text?: string; kind?: Kind; speaker?: string }) => void; onDelete: () => void; onOrder: (to: number) => void; onComment: () => void; onReset: () => void;
  onAsk: () => void; asking: boolean; variants: Variant[] | null; tailBase: number | null; onTailBase: (tb: number) => void;
}) {
  const [text, setText] = useState(line.text);
  const [speaker, setSpeaker] = useState(line.speaker);
  return (
    <section className="comic-card comic-balloon-tools" aria-label="Selected balloon">
      <h3>Panel {panel.index + 1}, line {line.n + 1} of {panel.lines.length}</h3>
      {panel.lines.length > 1 && <div className="comic-row" role="group" aria-label="Order">
        <button className="btn" disabled={line.n === 0} onClick={() => onOrder(line.n - 1)}>↑ Say earlier</button>
        <button className="btn" disabled={line.n === panel.lines.length - 1} onClick={() => onOrder(line.n + 1)}>↓ Say later</button>
        <span className="muted small">The order the voices speak the lines and the Short shows them; the numbers on the balloons show it. The balloon stays where it is.</span>
      </div>}
      <div className="comic-row">
        <label>Kind <select value={line.kind} onChange={e => onChange({ kind: e.target.value as Kind })}>{KINDS.map(k => <option key={k}>{k}</option>)}</select></label>
        {tailBase != null && line.kind !== "caption" && line.kind !== "sfx" && <div className="seg" role="group" aria-label="Where the tail leaves the balloon">
          <span className="muted small">Tail from</span>
          {([["left", 0.2], ["middle", 0.5], ["right", 0.8]] as const).map(([name, v]) =>
            <button key={name} className={Math.abs(tailBase - v) < 0.06 ? "on" : ""} aria-pressed={Math.abs(tailBase - v) < 0.06} onClick={() => onTailBase(v)}>{name}</button>)}
        </div>}
        {line.kind !== "caption" && line.kind !== "sfx" && <label>Speaker <input value={speaker} onChange={e => setSpeaker(e.target.value)} onBlur={() => speaker !== line.speaker && onChange({ speaker })} list="comic-speakers" /></label>}
      </div>
      <datalist id="comic-speakers">{panel.cast.map(c => <option key={c} value={c.toUpperCase()} />)}</datalist>
      <textarea rows={3} value={text} onChange={e => setText(e.target.value)} aria-label="Line text" />
      <div className="muted small">*italic* · **bold** · a new line (Enter here, Shift+Enter in the balloon itself, or " / ") breaks the balloon's line there; " // " splits it into two joined balloons, a pause in one speech. The voices read only the words.</div>
      <div className="comic-row">
        <button className="btn" disabled={text === line.text} onClick={() => onChange({ text })}>Save the words</button>
        <button className="btn" onClick={onComment}>Comment on this balloon</button>
        <button className="btn" onClick={onReset}>Back to auto place</button>
        <button className="btn danger" onClick={onDelete}>Delete the line</button>
      </div>
      <div className="comic-row">
        <button className="btn" disabled={asking} onClick={onAsk}>{asking ? "Finding other ways…" : variants ? "More ways to say this" : "Other ways to say this"}</button>
      </div>
      {variants && <ul className="comic-variants" aria-label="Other ways to say this">
        {variants.map((v, i) => <li key={i}><q>{v.text}</q> <span className="muted small">{v.note}{v.source ? ` · from ${v.source}` : ""}</span>
          {" "}<button className="linkish" onClick={() => { setText(v.text); onChange({ text: v.text }); }}>use</button></li>)}
        {variants.length === 0 && <li className="muted">No other ways came back.</li>}
      </ul>}
      <p className="muted small">Drag the balloon to move it, the square to resize, the dot to aim the tail, the diamond to slide where the tail leaves the balloon. Double-click a balloon to edit it in place, or an empty spot on the picture to add one. × or the Delete key removes the selected one; Undo puts it back.</p>
    </section>
  );
}

function PanelTools({ p, s, call, reload, addJob, rendering, renderLabel, fitting, onComment, onArea, onAdded, onMove, onDelete, moving }: {
  p: Panel; s: Strip; call: <T>(m: string, q: Record<string, unknown>) => Promise<T | undefined>; reload: () => Promise<void> | void; addJob: (j: Job, panel?: number) => void;
  rendering: boolean; renderLabel: string; fitting: boolean; onComment: () => void; onArea: () => void; onAdded: (ln: { kind: Kind; speaker: string; text: string }, n: number) => void;
  onMove: (to: number) => void; onDelete: () => void; moving: boolean;
}) {
  const [note, setNote] = useState("");
  const [desc, setDesc] = useState(p.description);
  const [kind, setKind] = useState<Kind>("speech");
  const [speaker, setSpeaker] = useState((p.cast[0] || "").toUpperCase());
  const [text, setText] = useState("");
  useEffect(() => setDesc(p.description), [p.description]);
  return (
    <section className="comic-card comic-panel-tools" id={`comic-tools-${p.index}`} aria-label={`Panel ${p.index + 1} tools`}>
      <div className="comic-take-head">
        <h3>Panel {p.index + 1} <span className="muted small">({p.cast.join(", ") || "no cast"})</span>
          {" "}<button className="linkish small" onClick={() => jumpTo(`comic-panel-${p.index}`)}>↑ Back to strip</button></h3>
        <div className="comic-row" role="group" aria-label={`Panel ${p.index + 1} order`}>
          <button className="btn" disabled={moving || p.index === 0} onClick={() => onMove(p.index - 1)} aria-label={`Move panel ${p.index + 1} earlier`}>← Earlier</button>
          <button className="btn" disabled={moving || p.index === s.panels.length - 1} onClick={() => onMove(p.index + 1)} aria-label={`Move panel ${p.index + 1} later`}>Later →</button>
          <button className="btn danger" disabled={moving || s.panels.length === 1} onClick={onDelete}>Delete panel</button>
        </div>
      </div>
      <label className="comic-field">What we see<textarea rows={3} value={desc} onChange={e => setDesc(e.target.value)} /></label>
      <div className="comic-row">
        <button className="btn" disabled={desc === p.description} onClick={async () => { await call("setPanel", { panel: p.index, description: desc }); await reload(); }}>Save the description</button>
        <button className="btn" onClick={onComment}>Comment on this panel</button>
        <button className="btn" onClick={onArea}>Mark an area to comment on</button>
      </div>
      <div className="comic-row">
        <input value={note} onChange={e => setNote(e.target.value)} placeholder="Note for this render only (optional)" aria-label={`Render note, panel ${p.index + 1}`} />
        <button className="btn take" disabled={rendering} onClick={async () => { const j = await call<Job>("render", { panel: p.index, note, count: 2 }); if (j) addJob(j, p.index); }}>{rendering ? renderLabel : p.art ? "Render 2 more" : "Render 2"}</button>
        <span title={p.art ? "Look at the art and put each balloon over its speaker (about 10 s)" : "Pick art for this panel first"}>
          <button className="btn" disabled={!p.art || fitting} onClick={async () => { const j = await call<Job>("fitArt", { panel: p.index }); if (j) addJob(j, p.index); }}>{fitting ? "Looking at the art…" : "Fit balloons to art"}</button></span>
      </div>
      {p.candidates.length > 0 && <div className="comic-cands">
        {p.candidates.map(c => <figure key={c.name} className={p.art?.endsWith(c.name) ? "on" : ""}>
          <img src={c.url} alt={`panel ${p.index + 1} candidate ${c.n}`} />
          <figcaption>{c.n}{p.art?.endsWith(c.name) ? " · in the strip" : <button className="linkish" onClick={async () => { await call("pickArt", { panel: p.index, name: c.name }); await reload(); }}>use</button>}</figcaption>
        </figure>)}
      </div>}
      <div className="comic-row comic-add">
        <select value={kind} onChange={e => setKind(e.target.value as Kind)} aria-label="New line kind">{KINDS.map(k => <option key={k}>{k}</option>)}</select>
        {kind !== "caption" && kind !== "sfx" && <input value={speaker} onChange={e => setSpeaker(e.target.value)} placeholder="Speaker" aria-label="New line speaker" list="comic-speakers" />}
        <input value={text} onChange={e => setText(e.target.value)} placeholder="A new line" aria-label={`New line, panel ${p.index + 1}`} />
        <button className="btn" disabled={!text.trim()} onClick={async () => {
          const ln = { kind, speaker, text };
          const r = await call<{ n: number }>("addLine", { panel: p.index, ...ln });
          if (!r) return;
          setText(""); await reload(); onAdded(ln, r.n);
        }}>Add</button>
      </div>
      {s.checks.filter(f => f.where.startsWith(`panel ${p.index + 1}`)).length > 0 && <p className="small warnish">See the checks above for this panel.</p>}
    </section>
  );
}

function CommentForm({ anchor, onSend, onCancel }: { anchor: string; onSend: (t: string) => void; onCancel: () => void }) {
  const [text, setText] = useState("");
  const a = anchor.split(":");
  const where = a[0] === "panel" ? `panel ${+a[1] + 1}` : a[0] === "line" ? `panel ${+a[1] + 1}, balloon ${+a[2] + 1}` : `an area of panel ${+a[1] + 1}`;
  return (
    <section className="comic-card" aria-label="New comment">
      <h3>Comment on {where}</h3>
      <textarea rows={3} value={text} onChange={e => setText(e.target.value)} autoFocus aria-label="Comment" />
      <div className="comic-row"><button className="btn take" disabled={!text.trim()} onClick={() => onSend(text)}>Send</button><button className="btn" onClick={onCancel}>Cancel</button></div>
    </section>
  );
}

function Comments({ t, threads, reload, after, addJob, s }: { t: Transport; threads: Thread[]; reload: () => void; after: () => Promise<void> | void; addJob: (j: Job) => void; s: Strip }) {
  const [reply, setReply] = useState<Record<string, string>>({});
  const [showDismissed, setShowDismissed] = useState(false);
  const open = threads.filter(th => showDismissed || !th.dismissed);
  const label = (anchor: string) => { const a = anchor.split(":"); return a[0] === "panel" ? `Panel ${+a[1] + 1}` : a[0] === "line" ? `Panel ${+a[1] + 1}, balloon ${+a[2] + 1}` : `Panel ${+a[1] + 1}, marked area`; };
  return (
    <section className="comic-card" aria-label="Comments">
      <h3>Comments {threads.some(th => th.dismissed) && <button className="linkish small" onClick={() => setShowDismissed(v => !v)}>{showDismissed ? "hide dismissed" : "show dismissed"}</button>}</h3>
      {!open.length && <p className="muted">No comments. Select a balloon, or use a panel's comment buttons.</p>}
      {open.map(th => <div key={th.thread} className={`comic-thread ${th.dismissed ? "dismissed" : ""}`}>
        <div className="muted small">{label(th.anchor)}</div>
        {th.items.map(it => <div key={it.id} className="comic-comment">
          <p><b>You:</b> {it.comment}</p>
          {it.state === "running" && <p className="muted"><span className="spin dark" /> thinking…</p>}
          {it.state === "failed" && <p className="status bad">{it.error}</p>}
          {it.answer && <p><b>Editor:</b> {it.answer}</p>}
          {it.proposal && it.proposal.outcome !== "answer" && <div className="comic-proposal">
            {it.proposal.outcome === "line" && <p>Proposed words for panel {it.proposal.panel}, line {it.proposal.line}: <q>{it.proposal.proposed}</q></p>}
            {it.proposal.outcome === "panel" && <p>Proposed description for panel {it.proposal.panel}: <q>{it.proposal.proposed}</q></p>}
            {it.proposal.outcome === "rerender" && <p>Re-render panel {it.proposal.panel} with: <q>{it.proposal.note}</q></p>}
            {it.applied ? <p className="muted small">Applied.</p> : <button className="btn take" onClick={async () => {
              const r = await t.request<{ result: Job & { id?: string } }>("commentApply", { id: it.id, stem: s.stem });
              if (r?.result && (r.result as Job).state === "running") addJob(r.result as Job);
              reload(); await after();
            }}>Apply</button>}
          </div>}
        </div>)}
        {!th.dismissed && <div className="comic-row">
          <input value={reply[th.thread] || ""} onChange={e => setReply({ ...reply, [th.thread]: e.target.value })} placeholder="Reply" aria-label="Reply" />
          <button className="btn" disabled={!(reply[th.thread] || "").trim()} onClick={async () => {
            await t.request("comment", { stem: s.stem, anchor: th.anchor, text: reply[th.thread], thread: th.thread }); setReply({ ...reply, [th.thread]: "" }); reload();
          }}>Reply</button>
          <button className="btn" onClick={async () => { await t.request("commentDismiss", { stem: s.stem, thread: th.thread }); reload(); }}>Dismiss</button>
        </div>}
      </div>)}
    </section>
  );
}

function PostBox({ s, call, reload }: { s: Strip; call: <T>(m: string, p: Record<string, unknown>) => Promise<T | undefined>; reload: () => Promise<void> | void }) {
  const [text, setText] = useState(s.post);
  useEffect(() => setText(s.post), [s.post]);
  return (
    <section className="comic-card" aria-label="Post text">
      <h3>Post text</h3>
      <p className="muted small">Goes with the strip on the Community tab and the site.</p>
      <textarea rows={4} value={text} onChange={e => setText(e.target.value)} aria-label="Post text" />
      <button className="btn" disabled={text === s.post} onClick={async () => { await call("setPost", { text }); await reload(); }}>Save the post text</button>
    </section>
  );
}

// ------------------------------------------------------------------ export and publish

function loadImage(url: string | null): Promise<HTMLImageElement | null> {
  if (!url) return Promise.resolve(null);
  return new Promise(res => { const i = new Image(); i.onload = () => res(i); i.onerror = () => res(null); i.src = url; });
}

export async function renderExports(s: Strip, L: { dialogue: string; sfx: string; upper: boolean }, boxes: (p: Panel) => PanelLayout) {
  await loadFaces(L.dialogue, L.sfx);
  const P = s.series.export.panel_px || 1080, g = s.series.export.gutter_px || 24, bar = s.series.branding.title_bar ? 90 : 0;
  const out = s.panels.filter(p => !p.hidden);    // a hidden panel never leaves the editor
  const imgs = await Promise.all(out.map(p => loadImage(p.artUrl)));
  const panels = out.map((p, i) => {
    const c = document.createElement("canvas"); c.width = P; c.height = P;
    const x = c.getContext("2d")!;
    drawPanel(x, imgs[i], p.lines, boxes(p), P, L);
    if (i === out.length - 1) {
      const sig = [s.series.branding.signature, s.series.branding.site].filter(Boolean).join(" · ");
      if (sig) { x.font = `700 26px "${L.dialogue}", sans-serif`; x.textAlign = "right"; x.textBaseline = "bottom"; x.lineWidth = 6; x.strokeStyle = "#fff"; x.fillStyle = "#000"; x.strokeText(sig, P - 22, P - 16); x.fillText(sig, P - 22, P - 16); }
    }
    x.lineWidth = 8; x.strokeStyle = "#000"; x.strokeRect(4, 4, P - 8, P - 8);
    return c;
  });
  const title = [s.series.series.title, s.number ? `#${s.number}` : "", s.stripTitle].filter(Boolean).join(" · ");
  const sheet = (cols: number, rows: number) => {
    const c = document.createElement("canvas"); c.width = cols * P + (cols + 1) * g; c.height = rows * P + (rows + 1) * g + bar;
    const x = c.getContext("2d")!; x.fillStyle = "#fff"; x.fillRect(0, 0, c.width, c.height);
    if (bar) { x.fillStyle = "#000"; x.font = `700 48px "${L.dialogue}", sans-serif`; x.textAlign = "left"; x.textBaseline = "middle"; x.fillText(title, g + 6, g + bar / 2); }
    panels.forEach((pc, i) => { const col = cols === 1 ? 0 : i, row = cols === 1 ? i : 0; x.drawImage(pc, g + col * (P + g), bar + g + row * (P + g)); });
    return c;
  };
  const n = panels.length;
  const site = s.series.branding.site || "";
  // The YouTube Short's frames (comic_youtube): 1080x1920, the series and
  // strip title above, one panel in the middle, the site below.
  const short = panels.map((pc, i) => {
    const c = document.createElement("canvas"); c.width = 1080; c.height = 1920;
    const x = c.getContext("2d")!; x.fillStyle = "#fff"; x.fillRect(0, 0, 1080, 1920);
    x.fillStyle = "#000"; x.textAlign = "center"; x.textBaseline = "middle";
    x.font = `64px "${L.sfx}", sans-serif`; x.fillText(s.series.series.title, 540, 190);
    x.font = `700 46px "${L.dialogue}", sans-serif`;
    x.fillText([s.number ? `#${s.number}` : "", s.stripTitle].filter(Boolean).join(" · "), 540, 280, 1000);
    x.drawImage(pc, 0, 420, 1080, 1080);
    x.font = `700 34px "${L.dialogue}", sans-serif`; x.fillStyle = "#555";
    x.fillText(`${i + 1} / ${n}`, 540, 1570);
    if (site) { x.fillStyle = "#000"; x.font = `700 40px "${L.dialogue}", sans-serif`; x.fillText(site, 540, 1680); }
    return c;
  });
  // The Community post's images: square, a band on top naming the strip.
  const post = panels.map((pc, i) => {
    const c = document.createElement("canvas"); c.width = 1080; c.height = 1080;
    const x = c.getContext("2d")!; x.fillStyle = "#fff"; x.fillRect(0, 0, 1080, 1080);
    x.fillStyle = "#000"; x.textAlign = "left"; x.textBaseline = "middle"; x.font = `700 38px "${L.dialogue}", sans-serif`;
    x.fillText(i === 0 ? title : `${s.series.series.title}${s.number ? ` #${s.number}` : ""} · ${i + 1}/${n}`, 42, 42, 996);
    x.drawImage(pc, 42, 84, 996, 996);
    return c;
  });
  const png = (c: HTMLCanvasElement) => c.toDataURL("image/png");
  return { row: png(sheet(n, 1)), stack: png(sheet(1, n)), panels: panels.map(png), short: short.map(png), post: post.map(png) };
}

function ExportButton({ t, s, L, boxes, finalChecks, reload, setNote }: { t: Transport; s: Strip; L: { dialogue: string; sfx: string; upper: boolean }; boxes: (p: Panel) => PanelLayout; finalChecks: () => Promise<Finding[]>; reload: () => Promise<void> | void; setNote: (n: string) => void }) {
  const [busy, setBusy] = useState(false);
  const go = async () => {
    setBusy(true);
    try {
      const stops = (await finalChecks()).filter(f => f.level === "stop");
      if (stops.length) { setNote(`Export held back: ${stops.map(f => `${f.where}: ${f.text}`).join("; ")}`); return; }
      const images = await renderExports(s, L, boxes);
      const r = await t.request<{ written: string[]; stopped: Finding[]; post: string }>("export", { stem: s.stem, images });
      setNote(r.stopped.length ? `Export held back: ${r.stopped.map(f => f.text).join("; ")}` : `Exported ${r.written.length} images into the manuscript's _illustrations folder.`);
      await reload();
    } catch (e) { setNote(`Export failed: ${(e as Error).message}`); } finally { setBusy(false); }
  };
  return <>
    <button className="btn take" disabled={busy} onClick={go}>{busy ? "Exporting…" : "Export"}</button>
    {s.exports.row && <a className="btn" href={s.exports.row} target="_blank" rel="noreferrer">Row PNG</a>}
    {s.exports.stack && <a className="btn" href={s.exports.stack} target="_blank" rel="noreferrer">Stack PNG</a>}
  </>;
}

interface Character { key: string; name: string; plateUrl: string; voiceId: string; voiceName: string; speed: number; }
interface FoundVoice { voice_id: string; name: string; labels?: Record<string, string>; preview_url: string; public_owner_id?: string; }

// Which voice speaks for each character (comic_voices; the series'
// _audio/cast.md, the same table every manuscript's audiobook uses). Open
// or folded is a personal setting: localStorage "comic.fold.voices".
// A silent WAV: played on the tap itself, it lets a phone (iOS Safari) play
// the same element again once a voice sample has come back from the server.
const SILENCE = (() => {
  const b = new Uint8Array(44 + 800), v = new DataView(b.buffer);
  const str = (o: number, x: string) => [...x].forEach((c, i) => b[o + i] = c.charCodeAt(0));
  str(0, "RIFF"); v.setUint32(4, 36 + 800, true); str(8, "WAVEfmt "); v.setUint32(16, 16, true);
  v.setUint16(20, 1, true); v.setUint16(22, 1, true); v.setUint32(24, 8000, true); v.setUint32(28, 8000, true);
  v.setUint16(32, 1, true); v.setUint16(34, 8, true); str(36, "data"); v.setUint32(40, 800, true); b.fill(128, 44);
  return `data:audio/wav;base64,${btoa(String.fromCharCode(...b))}`;
})();

// One visible player for everything this tab plays: the music beds, voice
// previews, a character's line. A play the browser holds back says so, and
// the player's own controls are there to start it by hand.
function usePlayer() {
  const audioEpoch = useAudioEpoch();
  const ref = useRef<HTMLAudioElement | null>(null);
  const [now, setNow] = useState<{ url: string; label: string } | null>(null);
  const [playing, setPlaying] = useState(false);
  const [msg, setMsg] = useState("");
  const start = (url: string, label: string) => {
    const a = ref.current; if (!a) return;
    setNow({ url, label }); setMsg("");
    a.src = url;
    a.play().catch(e => setMsg(`${label} did not start (${(e as Error).name}): press ▶ on the player.`));
  };
  // Tap ▶ on what is playing to stop it.
  const play = (url: string, label: string) => {
    if (now?.url === url && playing) { ref.current?.pause(); return; }
    start(url, label);
  };
  // For a sound that first has to be fetched: unlock the element now, on the tap.
  const prime = () => { const a = ref.current; if (a) { a.src = SILENCE; void a.play().catch(() => undefined); } };
  const isOn = (url: string) => playing && now?.url === url;
  const el = <div className="comic-player">
    <audio key={audioEpoch} ref={ref} controls preload="none" onPlay={() => setPlaying(true)} onPause={() => setPlaying(false)} onEnded={() => setPlaying(false)}
      onError={() => { if (ref.current?.src && !ref.current.src.startsWith("data:")) setMsg(`Could not load ${now?.label || "the sound"}.`); }} />
    <span className="muted small">{now ? (playing ? "Playing: " : "Loaded: ") + now.label : "Press ▶ beside a track or a voice."}</span>
    {msg && <span className="small warnish">{msg}</span>}
  </div>;
  return { el, play, start, prime, isOn };
}

function VoicesCard({ t, s }: { t: Transport; s: Strip }) {
  const [got, setGot] = useState<{ characters: Character[]; sound: string; modes: Record<string, string>; tracks: { name: string; url: string }[]; stripMusic: string; music: string } | null>(null);
  const [picking, setPicking] = useState("");
  const [search, setSearch] = useState("");
  const [library, setLibrary] = useState(false);
  const [found, setFound] = useState<FoundVoice[]>([]);
  const [busy, setBusy] = useState("");
  const [err, setErr] = useState("");
  const player = usePlayer();
  const load = useCallback(() => { t.request<typeof got>("voices", { stem: s.stem }).then(setGot).catch(e => setErr((e as Error).message)); }, [t, s.stem]);
  const save = async (method: string, params: Record<string, string>) => {
    setErr("");
    try { setGot(await t.request<typeof got>(method, { stem: s.stem, ...params })); } catch (e) { setErr((e as Error).message); }
  };
  const hasMusic = got ? got.sound === "voices+music" || got.sound === "music" : false;
  useEffect(load, [load]);
  const look = async () => {
    setBusy("search"); setErr("");
    try { setFound(await t.request<FoundVoice[]>("findVoices", { search, library })); }
    catch (e) { setErr((e as Error).message); } finally { setBusy(""); }
  };
  // The character's first balloon in this strip, or a stock line.
  const sample = (key: string) => {
    for (const p of s.panels) for (const l of p.lines) {
      const who = (l.speaker || "").toLowerCase().replace(/ /g, "-");
      if ((key === "narrator" && l.kind === "caption") || (who && who === key)) return l.text;
    }
    return "Every claim to perfect knowledge is a man admiring his own map.";
  };
  const hear = async (key: string) => {
    setBusy(`hear-${key}`); setErr(""); player.prime();
    try { player.start((await t.request<{ url: string }>("hearLine", { key, text: sample(key) })).url, `a line by ${chars.find(c => c.key === key)?.name || key}`); }
    catch (e) { setErr((e as Error).message); } finally { setBusy(""); }
  };
  // A voice's sample comes through this server (voiceSample): played from
  // ElevenLabs' own address it would go through the page's volume control
  // as silence. Fetched once per sample, then played from here.
  const [samples, setSamples] = useState<Record<string, string>>({});
  const sampleOf = async (v: FoundVoice) => {
    const have = samples[v.preview_url];
    if (have) { player.play(have, v.name); return; }
    setBusy(`sample-${v.voice_id}`); setErr(""); player.prime();
    try {
      const { url } = await t.request<{ url: string }>("voiceSample", { url: v.preview_url });
      setSamples(m => ({ ...m, [v.preview_url]: url })); player.start(url, v.name);
    } catch (e) { setErr((e as Error).message); } finally { setBusy(""); }
  };
  const choose = async (key: string, v: FoundVoice) => {
    setBusy(`set-${key}`); setErr("");
    try { await t.request("setVoice", { key, voiceId: v.voice_id, voiceName: v.name, publicOwnerId: v.public_owner_id || "" }); setPicking(""); load(); }
    catch (e) { setErr((e as Error).message); } finally { setBusy(""); }
  };
  const chars = got?.characters || [];
  const voiced = chars.filter(c => c.voiceId).length;
  return (
    <section className="comic-pubstatus" aria-label="Voices">
      <div className="comic-row">
        <b>Voices and music</b>
        <span className="muted small">{got ? `${voiced} of ${chars.length} characters have a voice · this strip's Short: ${got.modes[got.sound] || got.sound}${hasMusic ? (got.music ? `, music "${got.music}"` : ", no music") : ""}` : "…"}</span>
      </div>
      {err && <div className="status small">{err}</div>}
      {got && <div className="comic-music">
        <div className="comic-row">
          <label>Every Short in this series: <select value={got.sound} onChange={e => void save("setSound", { sound: e.target.value })}>
            {Object.entries(got.modes).map(([k, v]) => <option key={k} value={k}>{v}</option>)}
          </select></label>
          {hasMusic && <label>This strip's music: <select value={got.stripMusic} onChange={e => void save("setStripMusic", { music: e.target.value })}>
            <option value="">Its turn{got.stripMusic === "" && got.music ? ` (${got.music})` : ""}</option>
            {got.tracks.map(tr => <option key={tr.name} value={tr.name}>{tr.name}</option>)}
            <option value="none">No music</option>
          </select></label>}
        </div>
        {hasMusic && <ul className="comic-tracks">{got.tracks.map(tr => <li key={tr.name} className="comic-row">
          <button className="btn" disabled={!tr.url} aria-label={`${player.isOn(tr.url) ? "Stop" : "Play"} ${tr.name}`} onClick={() => player.play(tr.url, tr.name)}>{player.isOn(tr.url) ? "■" : "▶"}</button>
          <span className={tr.name === got.music ? "on" : ""}>{tr.name}{tr.name === got.music ? " · this strip" : ""}</span>
        </li>)}
          {!got.tracks.length && <li className="muted small">No music beds yet: series.toml [youtube] music_dir names their folder.</li>}
        </ul>}
        <div className="muted small">Changing the voices or the music makes this strip's Short count as new; the status box then offers "Upload a new Short".</div>
      </div>}
      <ul className="comic-voices">
        {chars.map(c => <li key={c.key}>
          <div className="comic-row">
            {c.plateUrl ? <img src={c.plateUrl} alt="" className="comic-voice-plate" /> : <span className="comic-voice-plate" />}
            <b>{c.name}</b>
            <span className="muted small">{c.voiceName || "no voice yet"}</span>
            {c.voiceId && <button className="btn" disabled={!!busy} onClick={() => hear(c.key)}>{busy === `hear-${c.key}` ? "Speaking…" : "Hear a line"}</button>}
            <button className="btn" onClick={() => { setPicking(picking === c.key ? "" : c.key); setFound([]); }}>{picking === c.key ? "Close" : c.voiceId ? "Change voice" : "Pick a voice"}</button>
          </div>
          {picking === c.key && <div className="comic-voice-pick">
            <div className="comic-row">
              <input value={search} onChange={e => setSearch(e.target.value)} onKeyDown={e => { if (e.key === "Enter") void look(); }}
                placeholder="e.g. warm male older calm" aria-label="Describe the voice" />
              <label className="small"><input type="checkbox" checked={library} onChange={e => setLibrary(e.target.checked)} /> ElevenLabs library</label>
              <button className="btn" disabled={busy === "search"} onClick={look}>{busy === "search" ? "Looking…" : "Find"}</button>
            </div>
            <ul>{found.map(v => <li key={v.voice_id} className="comic-row">
              <button className="btn" disabled={!v.preview_url} aria-label={`Play ${v.name}`} onClick={() => void sampleOf(v)}>{player.isOn(samples[v.preview_url] || "-") ? "■" : busy === `sample-${v.voice_id}` ? "…" : "▶"}</button>
              <span><b>{v.name}</b> <span className="muted small">{Object.values(v.labels || {}).filter(Boolean).join(" · ")}</span></span>
              <button className="btn take" disabled={!!busy} onClick={() => choose(c.key, v)}>{busy === `set-${c.key}` ? "Saving…" : "Use"}</button>
            </li>)}</ul>
          </div>}
        </li>)}
      </ul>
      <ShortPreview t={t} s={s} change={got ? `${got.sound}|${got.music}|${chars.map(c => c.voiceId).join(",")}` : ""} />
      {/* Last in the card, pinned to the screen's bottom while the card scrolls by. */}
      {player.el}
    </section>
  );
}

// The strip as a plain script on the clipboard: title, cast, and each
// panel's lines with the speaker in front (comicDraw scriptText).
function CopyScript({ s }: { s: Strip }) {
  const [note, setNote] = useState("");
  const title = [s.series.series.title, s.number ? `#${s.number}` : "", s.stripTitle].filter(Boolean).join(" · ");
  const copy = async () => {
    try { await navigator.clipboard.writeText(scriptText(title, s.panels)); setNote("Copied"); }
    catch { setNote("The browser would not copy; select the text from the strip's Doc instead."); }
    window.setTimeout(() => setNote(""), 2500);
  };
  return <div className="comic-row">
    <button className="btn" onClick={copy}>{note === "Copied" ? "Copied" : "Copy the script"}</button>
    <span className="muted small">{note && note !== "Copied" ? note : "Title, cast, and each panel's lines with who says them, ready to paste."}</span>
  </div>;
}

// The Short exactly as Upload would send it (shortPreview): the strip's
// conversation in its voices, the music, the frames. Nothing goes to YouTube;
// the video is kept, and Upload sends this same file while nothing changed.
function ShortPreview({ t, s, change }: { t: Transport; s: Strip; change: string }) {
  const audioEpoch = useAudioEpoch();
  const [got, setGot] = useState<{ url: string; seconds: number; sound: string } | null>(null);
  const [err, setErr] = useState("");
  // Whether the preview shown is made from the strip as it is now: asked
  // when the tab opens, so a made preview shows at once and the button
  // waits until a line, voice or the music changes.
  const [current, setCurrent] = useState(false);
  useEffect(() => {
    t.request<{ current: boolean; url?: string; seconds?: number; sound?: string }>("previewNow", { stem: s.stem })
      .then(r => { setCurrent(r.current); setGot(r.current ? { url: r.url!, seconds: r.seconds!, sound: r.sound! } : null); })
      .catch(() => setCurrent(false));
  }, [t, s.stem, s.exportsStale, change]);
  const { add, running } = useJobs(t, j => {
    if (j.state === "done") { setGot(j.result as typeof got); setCurrent(true); } else setErr(`The preview did not come: ${j.error}`);
  });
  const make = async () => {
    setErr(""); setGot(null);
    try { add(await t.request<Job>("shortPreview", { stem: s.stem })); } catch (e) { setErr((e as Error).message); }
  };
  const busy = running("preview");
  const why = !s.exports.row ? "Export the strip first (Strip tab): the Short is made from the export."
    : s.exportsStale ? "The strip changed after its export: export again on the Strip tab first." : "";
  return (
    <div className="comic-preview">
      <div className="comic-row">
        <b>The Short, before it goes out</b>
        <button className="btn take" disabled={busy || !!why || current} onClick={make}>{busy ? "Making it… (the voices take a moment)" : current ? "Up to date" : got ? "Make it again" : "Make the Short to watch"}</button>
      </div>
      <div className="muted small">{why || (current ? "This is the Short as the strip is now; Upload sends this video. Change a line, a voice or the music and it can be made again." : null) || "The whole conversation in these voices, with the music and the pictures, as Upload would send it. Nothing goes to YouTube. A changed line or voice is voiced again (a few hundred ElevenLabs characters); otherwise it is ready at once."}</div>
      {err && <div className="status small">{err}</div>}
      {got && <>
        <video key={audioEpoch} className="comic-preview-video" src={got.url} controls playsInline />
        <div className="muted small">{got.seconds} s · {got.sound}</div>
      </>}
    </div>
  );
}

// The Community post, posted by hand: YouTube's API cannot create one.
function CommunityKit({ t, stem, tick }: { t: Transport; stem: string; tick: number }) {
  const [kit, setKit] = useState<{ images: string[]; names: string[]; text: string; postUrl: string; posted: boolean; current: boolean } | null>(null);
  const [copied, setCopied] = useState(false);
  const load = useCallback(() => { t.request<typeof kit>("communityKit", { stem }).then(setKit).catch(() => setKit(null)); }, [t, stem]);
  useEffect(load, [load, tick]);
  if (!kit || !kit.images.length) return null;
  return (
    <section className="comic-pubstatus" aria-label="Community post">
      <div className="comic-row">
        <b>YouTube Community post</b>
        <span className="muted small">YouTube does not let programs post these, so this one is yours: save the images, copy the text, then post.</span>
      </div>
      <div className="comic-kit-images">{kit.images.map((u, i) => <a key={u} href={u} download={kit.names[i]} title="Save this image"><img src={u} alt={`post image ${i + 1}`} /></a>)}</div>
      <textarea readOnly rows={4} value={kit.text} aria-label="Post text" />
      <div className="comic-row">
        <button className="btn" onClick={async () => { await navigator.clipboard.writeText(kit.text); setCopied(true); window.setTimeout(() => setCopied(false), 2000); }}>{copied ? "Copied" : "Copy the text"}</button>
        {kit.images.map((u, i) => <a key={u} className="btn" href={u} download={kit.names[i]}>Image {i + 1}</a>)}
        {kit.postUrl && <a className="btn take" href={kit.postUrl} target="_blank" rel="noreferrer">Open YouTube Posts</a>}
        <button className="btn" onClick={async () => { await t.request("communityPosted", { stem, posted: !kit.posted }); load(); }}>
          {kit.posted ? (kit.current ? "Posted ✓ (undo)" : "Posted an older version (undo)") : "I posted it"}</button>
      </div>
    </section>
  );
}

interface PubStep { step: string; state: "done" | "waiting" | "unknown"; text: string; url: string; }

// Where the published strip has got to (comic_page.publish_status), checked
// when the strip opens, after each publish, and on Refresh. Nothing here is
// kept: each look asks GitHub and the site again.
function PublishStatus({ t, stem, tick, addJob, uploading }: { t: Transport; stem: string; tick: number; addJob: (j: Job) => void; uploading: boolean }) {
  const [got, setGot] = useState<{ checked: string; steps: PubStep[] } | null>(null);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState("");
  const check = useCallback(async () => {
    setBusy(true); setErr("");
    try { setGot(await t.request<{ checked: string; steps: PubStep[] }>("publishStatus", { stem })); }
    catch (e) { setErr((e as Error).message); } finally { setBusy(false); }
  }, [t, stem]);
  // Again when a Short upload starts or ends.
  useEffect(() => { void check(); }, [check, tick, uploading]);
  // After a publish, look again every 30 s for up to 15 minutes, until the
  // site shows it: its build takes a few minutes.
  useEffect(() => {
    if (!tick) return;
    const started = Date.now();
    const timer = window.setInterval(() => {
      if (Date.now() - started > 15 * 60_000) { window.clearInterval(timer); return; }
      void check();
    }, 30_000);
    return () => window.clearInterval(timer);
  }, [tick, check]);
  const mark = { done: "✓", waiting: "○", unknown: "?" };
  return (
    <section className="comic-pubstatus" aria-label="Publishing status">
      <div className="comic-row">
        <b>Publishing</b>
        <button className="btn" disabled={busy} onClick={check}>{busy ? "Checking…" : "Refresh"}</button>
        {got && <span className="muted small">checked {new Date(got.checked).toLocaleTimeString()}</span>}
        {err && <span className="small warnish">{err}</span>}
      </div>
      {got && <ol className="comic-pubsteps">
        {got.steps.map(st => <li key={st.step} className={st.state}>
          <span className="mark" aria-hidden>{mark[st.state]}</span> <b>{st.step}</b>: {st.text}
          {st.url && <> <a href={st.url} target="_blank" rel="noreferrer">open</a></>}
          {st.step === "YouTube Short" && st.state !== "done" && <> <button className="linkish small" disabled={uploading}
            onClick={async () => { const j = await t.request<Job>("youtubeShort", { stem, again: st.text.includes("older") }).catch(e => { setErr((e as Error).message); return null; }); if (j) addJob(j); }}>
            {uploading ? "uploading…" : st.text.includes("older") ? "Upload a new Short" : "Upload the Short"}</button></>}</li>)}
      </ol>}
    </section>
  );
}

function PublishButton({ t, s, setNote, onPublished, addJob }: { t: Transport; s: Strip; setNote: (n: string) => void; onPublished: () => void; addJob: (j: Job) => void }) {
  const [plan, setPlan] = useState<{ branch: string; files: string[]; repo: string; pr?: string } | null>(null);
  const [busy, setBusy] = useState(false);
  const run = async (dryRun: boolean) => {
    setBusy(true);
    try {
      const r = await t.request<{ branch: string; files: string[]; repo: string; pr?: string; updated?: boolean; merged?: boolean; mergeError?: string; into?: string }>("publish", { stem: s.stem, dryRun });
      setPlan(r);
      if (r.pr) {
        setNote(r.merged ? `Published: merged into ${r.into} (${r.pr}). The site shows it once its build finishes; the YouTube Short is being made and uploaded. The status below follows both.`
          : `Sent to GitHub (${r.pr}), but the merge did not go through: ${r.mergeError}`);
        onPublished();
        // The Short goes out in the same step (comic_youtube); once per export.
        const j = await t.request<{ id: string; state: string }>("youtubeShort", { stem: s.stem }).catch(e => { setNote(`The YouTube Short did not go: ${(e as Error).message}`); return null; });
        if (j) addJob(j as unknown as Job);
      }
    }
    catch (e) { setNote(`Publish: ${(e as Error).message}`); } finally { setBusy(false); }
  };
  // A disabled button shows no tooltip in most browsers, so the reason sits
  // on a wrapper and, while it holds, beside the button as well.
  const why = !s.exports.row ? "Export the strip first: Publish sends the exported images."
    : s.exportsStale ? "The strip changed after its last export: export again, then publish." : "";
  return <>
    <span className="comic-publish" title={why}>
      <button className="btn" disabled={busy || !!why} onClick={() => run(true)}>Publish…</button>
      {why && <span className="muted small"> {why}</span>}
    </span>
    {plan && !plan.pr && <div className="comic-pop" role="dialog" aria-label="Publish plan">
      <p>Sends the strip to the site repo (<code>{plan.repo}</code>) and merges it, so it goes on the website: {plan.files.length} files.</p>
      <ul className="small">{plan.files.map(f => <li key={f}>{f}</li>)}</ul>
      <div className="comic-row"><button className="btn take" disabled={busy} onClick={() => run(false)}>Publish to the website</button><button className="btn" onClick={() => setPlan(null)}>Cancel</button></div>
    </div>}
    {plan?.pr && <a className="btn" href={plan.pr} target="_blank" rel="noreferrer">Site PR</a>}
  </>;
}

