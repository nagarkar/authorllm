import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { VolumeSlider } from "./audioGain";
import { ParaNav } from "./ParaNav";
import { recall, remember } from "./remember";
import { VoicePicker } from "./ListenVoice";
import { deveditTransport, formsTransport, request, runsTransport, setManuscript, styleTransport, workbenchTransport, workflowTransport } from "./transport";
import { Workflows, WorkflowVoicePicker, parseRoute, routeItem } from "./Workflows";
import { StyleLaws } from "./StyleLaws";
import { Workbench } from "./Workbench";
import { DevEdit } from "./DevEdit";
import { MergeForms, type FormsActions, type FormsTab } from "./MergeForms";
import { FiltersLenses } from "./FiltersLenses";

// Mirrors audiobook.Session.status (authorlm/audiobook.py).
interface ChapterSummary { stem: string; title: string; total: number; generated: number; previewed: number; remaining: number; remainingCharacters: number; stitched: string | null; stitchStale: boolean; }
interface Moved { kind: string; detail: string[]; since: string | null; }
interface Section {
  id: string; ordinal: number; kind: string; level?: number | null; cast: string; voiceName: string; characters: number;
  firstWords: string; text: string; pronunciations: {term: string; say: string}[];
  take: string | null; preview: string | null; previewUrl: string | null; takeUrl: string | null;
  generatedAt: string | null; moved: Moved | null;
}
interface Chapter extends ChapterSummary { quality: string; durationSecs: number | null; sections: Section[]; stitchedUrl: string | null; inRetailSample: string[]; }
interface Job { id: number; kind: string; state: string; message: string; stem?: string | null; characters: number; done: number; of: number; ordinals?: number[]; at: string; finishedAt?: string; held?: boolean; link?: string; }
// A file whose tab the page did not push (the Doc side moved, or forms wait).
interface Held { file: string; state: string; message: string; }
interface Status {
  book: { title: string; quality: string; exportedAt: string | null; manuscript: string; chapters: ChapterSummary[] };
  chapter: Chapter | null;
  doc: { state: string; detail: string; at: string | null };
  export: { stale: boolean; changed: string[]; exported: string | null; reason: string };
  account: { remaining: number; used: number; limit: number; at: string } | null;
  jobs: { running: Job | null; queued: Job[]; recent: Job[] };
  held?: Held[]; formsLink?: string;
  previewVoice: { current: string; choices: string[]; missing: string[] };
}
type Source = "preview" | "take";

const fmt = (n: number) => n.toLocaleString();
// A stamp with a zone (the server writes UTC) reads in the viewer's local time;
// one without keeps its own digits, since its zone is unknown.
const when = (iso: string | null | undefined) => {
  if (!iso) return "";
  const d = new Date(iso);
  if (!/(Z|[+-]\d\d:?\d\d)$/.test(iso) || isNaN(d.getTime())) return iso.slice(0, 16).replace("T", " ");
  const p = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
};
const mmss = (s: number | null | undefined) => s == null ? "" : `${Math.floor(s / 60)}:${String(Math.floor(s % 60)).padStart(2, "0")}`;
type PageMode = "chapters" | "pron" | "devedit" | "forms" | "runs" | "style" | "workflows";
// #<manuscript>/<stem>, #<manuscript>/pron:<term>, #<manuscript>/devedit, #<manuscript>/forms or
// #<manuscript>/runs[:<filter|lens>:<name>] (Filters & lenses, with the open one),
// #<manuscript>/style[:<level>] (Style laws: all, guide:<name>, file:<name>, defaults),
// #<manuscript>/workflows[:<essay>/<instance>/<step>] (Workflows); a bare #<stem> opens
// on the server's -m manuscript.
// Every view, in menu order: its name and one line of what is inside.
const MODES: [PageMode, string, string][] = [
  ["chapters", "Browse", "Chapters: read, preview and render paragraphs"],
  ["pron", "Audio", "Audio settings: pronunciations"],
  ["devedit", "Dev edit", "The developmental edit"],
  ["forms", "Merge", "Merge forms: settle each tab's changes"],
  ["runs", "Filters", "Browse and edit the filters and lenses, and ask for runs on tabs"],
  ["style", "Style", "Style laws: browse, edit, add and retire, by level"],
  ["workflows", "Workflows", "The per-essay editing workflow: lists, letter, construction, wrap-up, filters"],
];
const modeLabel = (m: PageMode) => MODES.find(x => x[0] === m)?.[1] ?? m;
const parseHash = (): {ms: string; mode: PageMode; stem: string; term: string; tab?: string; item?: string} => {
  let h = decodeURIComponent(location.hash.replace(/^#/, ""));
  let ms = "";
  const slash = h.indexOf("/");
  if (slash >= 0) { ms = h.slice(0, slash); h = h.slice(slash + 1); }
  if (h.startsWith("pron")) return {ms, mode: "pron", stem: "", term: h.slice(5)};
  if (h === "devedit") return {ms, mode: "devedit", stem: "", term: ""};
  if (h === "runs" || h.startsWith("runs:")) return {ms, mode: "runs", stem: "", term: "", item: h.slice(5)};
  if (h === "forms" || h.startsWith("forms:")) return {ms, mode: "forms", stem: "", term: "", tab: h.slice(6)};
  if (h === "style" || h.startsWith("style:")) return {ms, mode: "style", stem: "", term: "", item: h.slice(6)};
  if (h === "workflows" || h.startsWith("workflows:")) return {ms, mode: "workflows", stem: "", term: "", item: h.slice(10)};
  return {ms, mode: "chapters", stem: h, term: ""};
};

export function App() {
  // The manuscript dropdown: every manuscript with an audio export. Nothing
  // loads until the choice is known, so no request goes to the wrong book.
  const [ms, setMs] = useState<string>("");
  const [manuscripts, setManuscripts] = useState<string[]>([]);
  useEffect(() => {
    request<{current: string; manuscripts: string[]}>("manuscripts", {})
      .then(r => {
        const asked = parseHash().ms;
        const pick = asked && r.manuscripts.includes(asked) ? asked : r.current;
        setManuscripts(r.manuscripts.includes(r.current) ? r.manuscripts : [r.current, ...r.manuscripts]);
        setManuscript(pick);
        setMs(pick);
      })
      .catch(err => setError((err as Error).message));
  }, []);
  const [status, setStatus] = useState<Status | null>(null);
  const [stem, setStem] = useState<string>(parseHash().stem);
  const [mode, setMode] = useState<PageMode>(parseHash().mode);
  const [term, setTerm] = useState<string>(parseHash().term);
  const [formsTabs, setFormsTabs] = useState<FormsTab[]>([]);
  // The manuscript's open forms, shared by every page (author's ask
  // 2026-11-21): polled from the database, cheap, and refreshed when the
  // page comes back to the front.
  const [formsSummary, setFormsSummary] = useState<{ open: number; ruled: number; tabs: Record<string, { open: number; ruled: number }> } | null>(null);
  useEffect(() => {
    let live = true;
    const load = () => formsTransport.request<{ open: number; ruled: number; tabs: Record<string, { open: number; ruled: number }> }>("summary", {})
      .then(v => { if (live) setFormsSummary(v); }).catch(() => {});
    void load();
    const timer = window.setInterval(load, 15000);
    const onVisible = () => { if (document.visibilityState === "visible") void load(); };
    document.addEventListener("visibilitychange", onVisible);
    return () => { live = false; window.clearInterval(timer); document.removeEventListener("visibilitychange", onVisible); };
  }, [ms, mode]);
  const [formsTab, setFormsTab] = useState<string>(parseHash().tab || "");
  const [runsItem, setRunsItem] = useState<string>(parseHash().mode === "runs" ? parseHash().item || "" : "");
  // The Style laws level (or essay) names what is looked at: it lives in the hash.
  const [styleLevel, setStyleLevel] = useState<string>(parseHash().mode === "style" ? parseHash().item || "" : "");
  // The Workflows essay, instance and step name what is looked at: the hash.
  const [wfItem, setWfItem] = useState<string>(parseHash().mode === "workflows" ? parseHash().item || "" : "");
  const [formsActions, setFormsActions] = useState<FormsActions | null>(null);
  const onFormsTabs = useCallback((tabs: FormsTab[], actions: FormsActions) => {
    setFormsTabs(tabs); setFormsActions(actions);
  }, []);
  const [error, setError] = useState<string>("");
  // The view menu and the voice-and-volume popover: open for a moment only.
  const [menuOpen, setMenuOpen] = useState(false);
  const [soundOpen, setSoundOpen] = useState(false);
  useEffect(() => {
    if (!menuOpen && !soundOpen) return;
    const onKey = (e: KeyboardEvent) => { if (e.key === "Escape") { setMenuOpen(false); setSoundOpen(false); } };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [menuOpen, soundOpen]);
  const [confirm, setConfirm] = useState<null | {label: string; run: () => Promise<void>}>(null);
  const [now, setNow] = useState<{source: Source; id: string} | null>(null);
  const [continuous, setContinuous] = useState(true);
  const audioRef = useRef<HTMLAudioElement>(null);
  const busy = !!(status?.jobs.running || status?.jobs.queued.length);

  // The chapter currently selected. A status reply for any other stem (a poll
  // still in flight when the user switched chapters) is stale and dropped, so
  // the view never shows one chapter while actions target another.
  const latestStem = useRef(stem);
  const latestMs = useRef(ms);

  const load = useCallback(async (s: string) => {
    const m = latestMs.current;
    if (!m) return;
    try {
      const st = await request<Status>("status", s ? {stem: s} : {});
      if (s !== latestStem.current || m !== latestMs.current) return;
      setStatus(st);
      setError("");
      if (!s && st.book.chapters.length) {
        // Open where the work is: the first chapter with something left, else the first.
        const last = recall(`authorlm.lastStem.${m}`);
        const first = st.book.chapters.find(c => c.stem === last)
          || st.book.chapters.find(c => c.remaining > 0) || st.book.chapters[0];
        setStem(first.stem);
      }
    } catch (err) { if (s === latestStem.current && m === latestMs.current) setError((err as Error).message); }
  }, []);

  useEffect(() => { latestStem.current = stem; latestMs.current = ms; load(stem); }, [ms, stem, load]);
  useEffect(() => {
    if (!ms) return;
    // Choices that survive a reload (author's rule 2026-11-21): the view and
    // its tab live in the URL; the last chapter per manuscript in storage.
    const rest = mode === "pron" ? (term ? `pron:${term}` : "pron") : mode === "devedit" ? mode
      : mode === "forms" ? (formsTab ? `forms:${formsTab}` : "forms")
      : mode === "runs" ? (runsItem ? `runs:${runsItem}` : "runs")
      : mode === "style" ? (styleLevel ? `style:${styleLevel}` : "style")
      : mode === "workflows" ? (wfItem ? `workflows:${wfItem}` : "workflows") : stem;
    history.replaceState(null, "", `#${encodeURIComponent(ms)}/${rest}`);
    if (mode === "chapters" && stem) remember(`authorlm.lastStem.${ms}`, stem);
  }, [ms, stem, mode, term, formsTab, runsItem, styleLevel, wfItem]);
  const switchManuscript = useCallback((name: string) => {
    audioRef.current?.pause();
    setNow(null);
    setStatus(null);
    setError("");
    setManuscript(name);
    latestStem.current = "";
    setStem("");
    setRunsItem("");
    setStyleLevel("");
    setWfItem("");
    setMs(name);
  }, []);
  const openWord = useCallback((t: string) => { setTerm(t); setMode("pron"); window.scrollTo({top: 0}); }, []);
  const openForms = useCallback(() => { setMode("forms"); window.scrollTo({top: 0}); }, []);
  useEffect(() => {
    const t = setInterval(() => load(stem), busy ? 2000 : 10000);
    return () => clearInterval(t);
  }, [ms, stem, busy, load]);

  const act = useCallback(async (method: string, params: Record<string, unknown>) => {
    try { await request<Job>(method, params); setError(""); await load(stem); }
    catch (err) { setError((err as Error).message); }
  }, [stem, load]);

  // An edited paragraph returns under a new id (the id hashes the text), so
  // the one playing, if it was edited, is gone: stop there rather than
  // jump to the top of the chapter.
  const onEdited = useCallback(async (id: string) => {
    setNow(cur => cur && cur.id === id ? null : cur);
    await load(stem);
  }, [stem, load]);

  // ------------------------------------------------------- playback
  const chapter = status?.chapter || null;
  const playable = useMemo(() => (chapter?.sections || []).filter(s => now ? (now.source === "preview" ? s.previewUrl : s.takeUrl) : false), [chapter, now]);

  const play = useCallback((source: Source, sec: Section) => {
    const url = source === "preview" ? sec.previewUrl : sec.takeUrl;
    if (!url || !audioRef.current) return;
    setNow({source, id: sec.id});
    audioRef.current.src = url;
    audioRef.current.play().catch((err: unknown) => {
      // A newer play() or step() swapped src while this load was pending: not a failure.
      if (err instanceof DOMException && err.name === "AbortError") return;
      // Clear the playing state only if it still points at this clip.
      setNow(cur => cur && cur.id === sec.id && cur.source === source ? null : cur);
      setError(`Could not play ¶ ${sec.ordinal} ${source}: ${(err as Error).message}`);
    });
    document.getElementById(`card-${sec.id}`)?.scrollIntoView({block: "center", behavior: "smooth"});
  }, []);

  const step = useCallback((dir: 1 | -1) => {
    if (!now) return;
    const i = playable.findIndex(s => s.id === now.id);
    const next = playable[i + dir];
    if (next) play(now.source, next);
    else setNow(null);
  }, [now, playable, play]);

  const onEnded = useCallback(() => { if (continuous) step(1); else setNow(null); }, [continuous, step]);

  // Previews render on first request (about a second and a half), so while
  // one paragraph plays, ask for the next: walking on never waits.
  useEffect(() => {
    if (!now || now.source !== "preview" || !continuous) return;
    const i = playable.findIndex(s => s.id === now.id);
    const next = playable[i + 1]?.previewUrl;
    if (next) fetch(next, {method: "HEAD"}).catch(() => {});
  }, [now, playable, continuous]);

  // ------------------------------------------------------- render
  if (error && !status) return <div className="boot bad">{error}</div>;
  if (!status) return <div className="boot">Opening {ms || "the audiobook"}…</div>;
  const {book, doc, account, jobs} = status;
  const stale = status.export;
  const refreshing = [jobs.running, ...jobs.queued].some(j => j && j.kind === "refresh");
  const pushing = [jobs.running, ...jobs.queued].some(j => j && j.kind === "push");
  const pulling = [jobs.running, ...jobs.queued].some(j => j && j.kind === "pull");
  const docBusy = pushing || pulling;
  const cur = book.chapters.find(c => c.stem === stem);

  return (
    <div className="page">
      <header>
        {/* One compact bar on every width (owner's ask 2026-11-26, "Use standard
            UI controls like drop-downs, … menus, etc."): the view's name opens a
            menu of every view, the manuscript is a drop-down of short keys, and
            the speaker opens a popover with the voice and volume. The page is a
            640-px column on every screen, so desktop gets the same bar. Which
            view is open lives in the URL hash (below); whether the menu or the
            popover is open is not kept: it is a moment, not a choice. */}
        <div className="topbar">
          <img className="brand-icon" src="/icon-192.png" alt="AuthorLM" />
          <button className="view-pick" aria-haspopup="menu" aria-expanded={menuOpen} onClick={() => { setSoundOpen(false); setMenuOpen(o => !o); }}
            title={book.title}>{modeLabel(mode)}{mode === "forms" && formsSummary ? ` · ${formsSummary.open - formsSummary.ruled}` : ""} <span aria-hidden="true">▾</span></button>
          {manuscripts.length > 1 && <select className="ms-pick" value={ms} onChange={e => switchManuscript(e.target.value)} aria-label="Manuscript" title={book.title}>
            {manuscripts.map(name => <option key={name} value={name}>{name}</option>)}
          </select>}
          <div className="pop-wrap">
            <button className="chip icon" aria-label="Voice and volume" aria-haspopup="dialog" aria-expanded={soundOpen}
              onClick={() => { setMenuOpen(false); setSoundOpen(o => !o); }}>🔊</button>
            {soundOpen && <>
              <div className="pop-backdrop" onClick={() => setSoundOpen(false)} />
              <div className="popover" role="dialog" aria-label="Voice and volume">
                {mode === "chapters" && <label className="pop-row"><span>Preview voice</span><select className="voice-pick" value={status.previewVoice.current} aria-label="Preview voice"
                  onChange={async e => {
                    audioRef.current?.pause();
                    setNow(null);
                    try { await request("previewVoice", {voice: e.target.value}); setError(""); await load(stem); }
                    catch (err) { setError((err as Error).message); }
                  }}>
                  {status.previewVoice.choices.map(v => {
                    const missing = status.previewVoice.missing.includes(v);
                    return <option key={v} value={v} disabled={missing}>{missing ? `${v} (not installed on this Mac)` : v}</option>;
                  })}
                </select></label>}
                {(mode === "forms" || mode === "devedit") && <label className="pop-row"><span>Listen voice</span><VoicePicker manuscript={ms} /></label>}
                {mode === "workflows" && <label className="pop-row"><span>Listen voice</span><WorkflowVoicePicker manuscript={ms} /></label>}
                <VolumeSlider />
                {account && <div className="pop-note">{fmt(account.remaining)} ElevenLabs characters left</div>}
              </div>
            </>}
          </div>
        </div>
        {menuOpen && <div className="sheet-backdrop" onClick={e => { if (e.target === e.currentTarget) setMenuOpen(false); }}>
          <nav className="sheet" role="menu" aria-label="Pages">
            <div className="sheet-head">
              <span className="display">{book.title}</span>
              <button className="close" onClick={() => setMenuOpen(false)} aria-label="Close the menu">✕</button>
            </div>
            {account && <div className="sheet-note">{fmt(account.remaining)} ElevenLabs characters left</div>}
            {MODES.map(([m, label, about]) => {
              const count = m === "forms" && formsSummary ? formsSummary.open - formsSummary.ruled : null;
              return <button key={m} role="menuitemradio" aria-checked={mode === m} className={`sheet-item${mode === m ? " on" : ""}`}
                onClick={() => { setMode(m); setMenuOpen(false); window.scrollTo({top: 0}); }}>
                <b>{label}{count !== null ? ` · ${count}` : ""}</b><span>{about}</span></button>;
            })}
            <a role="menuitem" className="sheet-item" href={`/try-text${location.hash}`}><b>Audition</b><span>Try things out: read pasted text aloud</span></a>
          </nav>
        </div>}
        {(mode === "chapters" || (mode === "forms" && formsTabs.length > 0)) && <div className="bar hrow">
          {mode === "chapters" && <select value={stem} onChange={e => { setNow(null); setStem(e.target.value); }} aria-label="Chapter">
            {book.chapters.map(c => (
              <option key={c.stem} value={c.stem}>
                {c.title} — {c.generated}/{c.total} recorded{c.stitched ? " ✓" : ""}
              </option>
            ))}
          </select>}
          {mode === "forms" && formsTabs.length > 0 && <select value={formsTabs.some(t => t.file === formsTab) ? formsTab : formsTabs[0].file}
            onChange={e => setFormsTab(e.target.value)} aria-label="Tab">
            {formsTabs.map(t => <option key={t.file} value={t.file}>{t.file.replace(/\.md$/, "")} — {formsTabLabel(t)}</option>)}
          </select>}
        </div>}
        {mode === "forms" && formsTabs.length > 0 && (() => {
          const cur = formsTabs.find(t => t.file === formsTab) ?? formsTabs[0];
          const waiting = cur.merging || cur.queued >= 0;
          const all = formsTabs.filter(t => t.ready && !t.merging && t.queued < 0);
          return <div className="bar hrow">
            <button className="btn take" disabled={!cur.ready || waiting} onClick={() => formsActions?.mergeTab(cur.file)}>
              {cur.merging ? "Merging…" : cur.queued >= 0 ? "In the queue" : "Merge this tab"}
            </button>
            <button className="btn" disabled={!all.length} onClick={() => formsActions?.mergeAll()}>
              Merge all{all.length ? ` (${all.length})` : ""}
            </button>
          </div>;
        })()}
        {mode === "chapters" && <div className="bar hrow actions">
          <button className="chip" onClick={() => act("refresh", {stem})} title="Export and preview what changed on disk" aria-label="Refresh">↻</button>
          {chapter && <ParaNav count={chapter.sections.length} storeKey={`authorlm.para.${ms}.${stem}`} />}
          {stem && <>
            <button className="chip" onClick={() => act("pull", {stem})} disabled={docBusy} aria-label="Pull from the Doc"
              title="Bring this chapter's tab down from the Google Doc">{pulling ? "…" : "⬇"}</button>
            <button className="chip" onClick={() => act("push", {stem})} disabled={docBusy} aria-label="Push to the Doc"
              title={`Push this chapter's file to its tab of the Google Doc. ${doc.at ? `Last pushed ${when(doc.at)}.` : "No push recorded yet."}${doc.state ? ` ${doc.state}` : ""}`}>{pushing ? "…" : "⬆"}</button>
          </>}
        </div>}
        {stale.stale && (
          <div className="stale" role="status">
            <span>Changed since the export: {stale.changed.length ? stale.changed.join(", ") : stale.reason}</span>
            <span className="stale-note">{refreshing ? <><span className="spin dark" /> re-exporting…</> : "re-exporting shortly"}</span>
          </div>
        )}
      </header>

      {error && <div className="status bad">{error}</div>}
      {mode === "pron" && <Workbench key={ms} transport={workbenchTransport} manuscript={ms} initialTerm={term || undefined} />}
      {mode === "devedit" && <DevEdit key={ms} transport={deveditTransport} manuscript={ms} />}
      {mode === "forms" && <MergeForms key={ms} transport={formsTransport} manuscript={ms} tab={formsTab} onTabs={onFormsTabs} />}
      {mode === "style" && <StyleLaws key={ms} transport={styleTransport} manuscript={ms} level={styleLevel}
        onLevel={l => { setStyleLevel(l); window.scrollTo({top: 0}); }} />}
      {mode === "workflows" && <Workflows key={ms} transport={workflowTransport} lintTransport={runsTransport} manuscript={ms} route={parseRoute(wfItem)}
        onRoute={r => setWfItem(routeItem(r))} />}
      {mode === "runs" && <FiltersLenses key={ms} transport={runsTransport} manuscript={ms} open={runsItem} onOpen={setRunsItem} />}
      {mode === "chapters" && <JobStrip jobs={jobs} held={status.held || []} onForms={openForms} />}

      {mode === "chapters" && chapter && cur && (
        <ChapterBar chapter={chapter}
          onGenerateAll={() => setConfirm({
            label: `Render ${chapter.remaining} paragraph(s) of ${chapter.title} — ${fmt(chapter.remainingCharacters)} characters?`,
            run: () => act("generate", {stem, remaining: true}),
          })}
          onStitch={() => act("stitch", {stem})} />
      )}

      {confirm && (
        <div className="bar confirm">
          <span>{confirm.label}</span>
          <button className="btn gen" onClick={async () => { const r = confirm.run; setConfirm(null); await r(); }}>Yes, render</button>
          <button className="btn plain" onClick={() => setConfirm(null)}>No</button>
        </div>
      )}

      {mode === "chapters" && chapter && chapter.sections.map(sec => (
        <Card key={sec.id} sec={sec} stem={stem}
          retail={chapter.inRetailSample.includes(sec.id)}
          playing={now?.id === sec.id ? now.source : null}
          onPlay={play} onWord={openWord} onEdited={onEdited} onForms={openForms}
          onGenerate={() => act("generate", {stem, ids: [sec.id]})}
          onRetake={() => setConfirm({
            label: `Re-render ¶ ${sec.ordinal} — ${fmt(sec.characters)} characters? The current take is replaced.`,
            run: () => act("retake", {stem, ids: [sec.id]}),
          })} />
      ))}

      {mode === "chapters" && <footer className={now ? "player on" : "player"}>
        <div className="player-row">
          <span className="now display">{now ? `¶ ${playable.find(s => s.id === now.id)?.ordinal ?? "?"} · ${now.source}` : "nothing playing"}</span>
          <button className="nav" onClick={() => step(-1)} disabled={!now} aria-label="Previous">⏮</button>
          <button className="nav" onClick={() => step(1)} disabled={!now} aria-label="Next">⏭</button>
          <button className={`chip${continuous ? " on" : ""}`} aria-pressed={continuous} onClick={() => setContinuous(!continuous)}>walk on</button>
        </div>
        <audio ref={audioRef} controls onEnded={onEnded} />
      </footer>}
    </div>
  );
}

// A link to the Merge forms page, where the two versions of a tab are settled.
function FormsLink({href, onForms}: {href?: string; onForms: () => void}) {
  return <> <a href={href || "#"} onClick={e => { e.preventDefault(); onForms(); }}>Open Merge forms</a></>;
}
const jobName = (kind: string) => kind === "autopush" ? "push after edit" : kind;

function JobStrip({jobs, held, onForms}: {jobs: Status["jobs"]; held: Held[]; onForms: () => void}) {
  const r = jobs.running;
  const last = jobs.recent[jobs.recent.length - 1];
  const notes = held.filter(h => !(last && last.held && last.message === h.message));
  if (!r && !jobs.queued.length && !last && !notes.length) return null;
  return (
    <div className="jobs">
      {r && <div className="job running">
        <span className="spin" /> <b>{jobName(r.kind)}</b>{r.stem ? ` ${r.stem}` : ""}{r.of ? ` ${r.done}/${r.of}` : ""}{r.characters ? ` · ${fmt(r.characters)} chars` : ""}
        {r.message ? <span className="small"> — {r.message}</span> : null}
      </div>}
      {jobs.queued.length > 0 && <div className="job small">{jobs.queued.length} queued: {jobs.queued.map(j => `${jobName(j.kind)}${j.ordinals ? " ¶ " + j.ordinals.join(",") : ""}`).join(" · ")}</div>}
      {!r && last && <div className={`job small ${last.state === "failed" ? "bad" : last.held ? "warn" : "ok"}`}>
        {jobName(last.kind)}{last.stem ? ` ${last.stem}` : ""}{last.ordinals ? ` ¶ ${last.ordinals.join(",")}` : ""}: {last.message} ({when(last.finishedAt)})
        {last.link && <FormsLink href={last.link} onForms={onForms} />}
      </div>}
      {notes.map(h => <div key={h.file} className="job small warn">{h.message}<FormsLink onForms={onForms} /></div>)}
    </div>
  );
}

function ChapterBar({chapter, onGenerateAll, onStitch}: {chapter: Chapter; onGenerateAll: () => void; onStitch: () => void}) {
  const ready = chapter.remaining === 0 && chapter.total > 0;
  return (
    <div className="chapter-bar">
      <div className="counts">
        <b className="display big">{chapter.generated}/{chapter.total}</b> rendered · {chapter.previewed} previewed
        {chapter.remaining > 0 && <> · <span className="warn">{chapter.remaining} left, {fmt(chapter.remainingCharacters)} chars</span></>}
        {chapter.stitched && <> · stitched {mmss(chapter.durationSecs)}{chapter.stitchStale ? <span className="warn"> (stale)</span> : null}</>}
      </div>
      <div className="actions">
        {chapter.remaining > 0 && <button className="btn gen" onClick={onGenerateAll}>✦ Generate remaining · {fmt(chapter.remainingCharacters)}</button>}
        <button className="btn take" onClick={onStitch} disabled={!ready} title={ready ? "" : "Every paragraph needs a take first"}>
          {chapter.stitched ? (chapter.stitchStale ? "Re-stitch (stale)" : "Re-stitch") : "Stitch"}
        </button>
      </div>
      {chapter.stitchedUrl && <audio className="stitched" controls preload="none" src={chapter.stitchedUrl} />}
    </div>
  );
}

interface SourceBlock { file: string; line: number; markdown: string; warning?: string; link?: string; }

function Card({sec, stem, retail, playing, onPlay, onWord, onEdited, onForms, onGenerate, onRetake}: {
  sec: Section; stem: string; retail: boolean; playing: Source | null;
  onPlay: (s: Source, sec: Section) => void; onWord: (term: string) => void; onEdited: (id: string) => Promise<void>;
  onForms: () => void;
  onGenerate: () => void; onRetake: () => void;
}) {
  const badge = sec.kind === "heading" ? `H${sec.level ?? ""}` : "¶";
  // Editing on the spot (2026-10-26): the box holds the paragraph's markdown
  // as it is in the file; Save writes it back and the server re-exports, so
  // the card comes back under a new id with nothing rendered.
  const [edit, setEdit] = useState<null | {where: string; text: string; warning?: string; link?: string}>(null);
  const [saving, setSaving] = useState<"" | "opening" | "saving">("");
  const [editError, setEditError] = useState("");
  const openEdit = async () => {
    setSaving("opening"); setEditError("");
    try {
      const src = await request<SourceBlock>("source", {stem, id: sec.id});
      setEdit({where: `${src.file}:${src.line}`, text: src.markdown, warning: src.warning, link: src.link});
    } catch (err) { setEditError((err as Error).message); }
    setSaving("");
  };
  const save = async () => {
    if (!edit) return;
    setSaving("saving"); setEditError("");
    try {
      const r = await request<{changed: boolean}>("edit", {stem, id: sec.id, markdown: edit.text});
      setEdit(null);
      setSaving("");
      // The card remounts under the paragraph's new id once the refresh
      // lands; there is nothing to say on this one.
      if (r.changed) await onEdited(sec.id);
    } catch (err) { setEditError((err as Error).message); setSaving(""); }
  };
  const cancel = () => { setEdit(null); setEditError(""); };
  // The overlay (2026-10-26, the author: the card "is jumping around quite
  // a bit if I'm also playing some audio"): the box is fixed over the page,
  // so the player can walk on and scroll beneath it. Closing it saves, as
  // the in-place box did; Cancel is the one way out that writes nothing.
  // Escape closes (and saves); a save that fails keeps the box open.
  useEffect(() => {
    if (!edit) return;
    const onKey = (e: KeyboardEvent) => { if (e.key === "Escape") { e.preventDefault(); void save(); } };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  });
  return (
    <article id={`card-${sec.id}`} className={`card${playing ? " playing" : ""}${sec.take ? " done" : ""}`}>
      <div className="card-head">
        <span className="ord display">{sec.ordinal}</span>
        <span className={`badge ${sec.kind}`}>{badge}</span>
        {retail && <span className="retail" title="In the retail sample">◇ sample</span>}
        <span className="cast">{sec.cast}</span>
        <span className="voice">{sec.voiceName}</span>
        <span className={`state ${sec.take ? "done" : sec.preview ? "previewed" : "none"}`} title={sec.take ? `take ${when(sec.generatedAt)}` : ""}>
          {sec.take ? "rendered" : sec.preview ? "preview" : "no preview"}
        </span>
      </div>
      <p className="text" onDoubleClick={openEdit} title="Double-tap to edit">{sec.text}</p>
      {editError && !edit && <div className="moved bad-note">{editError}</div>}
      {edit && <div className="overlay" onClick={e => { if (e.target === e.currentTarget) void save(); }}>
        <div className="overlay-box" role="dialog" aria-modal="true" aria-label={`Edit ¶ ${sec.ordinal}`}>
          <div className="overlay-head">
            <span className="display">Edit ¶ {sec.ordinal}</span>
            <span className="where">{edit.where}</span>
            <button className="close" onClick={() => void save()} disabled={saving === "saving"} aria-label="Save and close">✕</button>
          </div>
          {edit.warning && <div className="moved">{edit.warning}<FormsLink href={edit.link} onForms={() => { cancel(); onForms(); }} /></div>}
          <textarea className="markdown" value={edit.text}
            onChange={e => setEdit({...edit, text: e.target.value})} aria-label={`Markdown of ¶ ${sec.ordinal}`} autoFocus />
          {editError && <div className="moved bad-note">{editError}</div>}
          <div className="edit-row">
            <span className="hint">Closing saves. Esc or ✕ too.</span>
            <button className="btn plain" onClick={cancel} disabled={saving === "saving"}>Cancel</button>
            <button className="btn gen" onClick={() => void save()} disabled={saving === "saving"}>{saving === "saving" ? "Saving…" : "Save & close"}</button>
          </div>
        </div>
      </div>}
      {sec.pronunciations.length > 0 && <div className="alias">
        {sec.pronunciations.map(p => <button key={p.term} className="word" onClick={() => onWord(p.term)} title="Open in the pronunciation workbench">{p.term} → {p.say}</button>)}
      </div>}
      {sec.moved && <div className="moved">changed since {when(sec.moved.since) || "its take"}: {sec.moved.detail.join(", ")}</div>}
      <div className="actions seg">
        {!edit && <button className="btn plain" onClick={openEdit} disabled={saving === "opening"}>{saving === "opening" ? "…" : "✎ Edit"}</button>}
        {sec.previewUrl && <button className={`btn preview${playing === "preview" ? " on" : ""}`} onClick={() => onPlay("preview", sec)}>{playing === "preview" ? "◼" : "▶"} Preview</button>}
        {sec.takeUrl && <button className={`btn take${playing === "take" ? " on" : ""}`} onClick={() => onPlay("take", sec)}>{playing === "take" ? "◼" : "▶"} Take</button>}
        {sec.take
          ? <button className="btn retake" onClick={onRetake}>↺ Retake · {fmt(sec.characters)}</button>
          : <button className="btn gen" onClick={onGenerate}>✦ Generate · {fmt(sec.characters)}</button>}
      </div>
    </article>
  );
}

// The Tab menu's count: forms to rule are only those the tab still holds;
// a form gone from the tab (or from a tab not found) counts as invalid.
// A tab changed on both sides also counts its conflict cards.
function formsTabLabel(t: FormsTab): string {
  if (t.merging) return "merging now";
  if (t.queued >= 0) return t.queued ? `queued to merge, ${t.queued} ahead` : "queued to merge, next";
  const decided = t.count - t.toRule - t.invalid;
  return [t.conflicts ? `${t.conflicts} conflict${t.conflicts === 1 ? "" : "s"}` : null,
    t.toRule ? `${t.toRule} to rule` : decided ? "all ruled, ready to merge" : null,
    t.toRule && decided ? `${decided} decided` : null,
    t.invalid ? `${t.invalid} invalid` : null].filter(Boolean).join(", ");
}
