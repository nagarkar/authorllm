import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { VolumeSlider, useAudioEpoch } from "./audioGain";
import { ParaNav } from "./ParaNav";
import { chapterHash, loadDraft, loadTime, parseChapterHash, retryUrl, saveDraft, saveTime, seekWhenReady, watchLoad, type Clip, type Draft, type Source } from "./listenPlace";
import { recall, remember } from "./remember";
import { ReadList } from "./ReadingList";
import { after, loadList, loadReading, saveList, saveReading } from "./readList";
import { VoicePicker } from "./ListenVoice";
import { boardsTransport, comicTransport, deveditTransport, formsTransport, request, runsTransport, setManuscript, styleTransport, workbenchTransport, workflowTransport } from "./transport";
import { Boards } from "./Boards";
import { Comic } from "./Comic";
import { Workflows, WorkflowPingPicker, WorkflowVoicePicker, parseRoute, routeItem } from "./Workflows";
import { StyleLaws } from "./StyleLaws";
import { Workbench } from "./Workbench";
import { DevEdit } from "./DevEdit";
import { MergeForms, type FormsActions, type FormsTab } from "./MergeForms";
import { FiltersLenses } from "./FiltersLenses";
import { BatchProgress, Narration, NarrationDoors, type Batch, type NarrationTab } from "./Narration";
import { CardComments, DismissedComments, EarlierComments, placeComments, useParaComments } from "./ParaComments";
import { commentCount } from "./commentThreads";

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
interface Job { id: number; kind: string; state: string; message: string; stem?: string | null; characters: number; done: number; of: number; ids?: string[]; ordinals?: number[]; at: string; finishedAt?: string; held?: boolean; link?: string; batch?: number; stop?: boolean; }
// A file whose tab the page did not push (the Doc side moved, or forms wait).
interface Held { file: string; state: string; message: string; }
interface Status {
  book: { title: string; quality: string; exportedAt: string | null; manuscript: string; chapters: ChapterSummary[] };
  chapter: Chapter | null;
  doc: { state: string; detail: string; at: string | null };
  export: { stale: boolean; changed: string[]; exported: string | null; reason: string };
  account: { remaining: number; used: number; limit: number; at: string } | null;
  jobs: { running: Job | null; queued: Job[]; recent: Job[]; batch: Batch | null };
  held?: Held[]; formsLink?: string;
  previewVoice: { current: string; choices: string[]; missing: string[] };
}

const fmt = (n: number) => n.toLocaleString();
// A stamp with a zone (the server writes UTC) reads in the viewer's local time;
// one without keeps its own digits, since its zone is unknown.
const SENDING_MS = 700;
const when = (iso: string | null | undefined) => {
  if (!iso) return "";
  const d = new Date(iso);
  if (!/(Z|[+-]\d\d:?\d\d)$/.test(iso) || isNaN(d.getTime())) return iso.slice(0, 16).replace("T", " ");
  const p = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
};
const mmss = (s: number | null | undefined) => s == null ? "" : `${Math.floor(s / 60)}:${String(Math.floor(s % 60)).padStart(2, "0")}`;
type PageMode = "chapters" | "narration" | "pron" | "devedit" | "forms" | "runs" | "style" | "workflows" | "boards" | "comic";
// #<manuscript>/<stem>, #<manuscript>/narration[:voices] (Narration.tsx), #<manuscript>/pron:<term>, #<manuscript>/devedit, #<manuscript>/forms or
// #<manuscript>/runs[:<filter|lens>:<name>] (Filters & lenses, with the open one),
// #<manuscript>/style[:<level>] (Style laws: all, guide:<name>, file:<name>, defaults),
// #<manuscript>/workflows[:<essay>/<instance>/<step>] (Workflows),
// #<manuscript>/boards[:<board>[/<topic>]] (Boards, Boards.tsx),
// #<manuscript>/comic[:<stem>] (Strips, Comic.tsx: the open strip); a bare #<stem> opens
// on the server's -m manuscript.
// Every view, in menu order: its name and one line of what is inside.
const MODES: [PageMode, string, string][] = [
  ["chapters", "Browse", "Chapters: read, preview and render paragraphs"],
  ["narration", "Narration", "The paid ElevenLabs voices, and several chapters generated or joined at once"],
  ["pron", "Audio", "Audio settings: pronunciations"],
  ["devedit", "Dev edit", "The developmental edit"],
  ["forms", "Merge", "Merge forms: settle each tab's changes"],
  ["runs", "Filters", "Browse and edit the filters and lenses, and ask for runs on tabs"],
  ["style", "Style", "Style laws: browse, edit, add and retire, by level"],
  ["workflows", "Workflows", "The per-essay editing workflow: lists, letter, construction, wrap-up, filters"],
  ["boards", "Boards", "An essay beside its past versions, coloured by shared topic, to merge from"],
  ["comic", "Strips", "Comic strips: takes, art, balloons, comments, export and publish (a comic series only)"],
];
const modeLabel = (m: PageMode) => MODES.find(x => x[0] === m)?.[1] ?? m;
const parseHash = (): {ms: string; mode: PageMode; stem: string; term: string; tab?: string; item?: string; clip?: Clip | null} => {
  let h = decodeURIComponent(location.hash.replace(/^#/, ""));
  let ms = "";
  const slash = h.indexOf("/");
  if (slash >= 0) { ms = h.slice(0, slash); h = h.slice(slash + 1); }
  if (h.startsWith("pron")) return {ms, mode: "pron", stem: "", term: h.slice(5)};
  if (h === "narration" || h === "narration:voices") return {ms, mode: "narration", stem: "", term: "", tab: h.slice(10)};
  if (h === "devedit") return {ms, mode: "devedit", stem: "", term: ""};
  if (h === "runs" || h.startsWith("runs:")) return {ms, mode: "runs", stem: "", term: "", item: h.slice(5)};
  if (h === "forms" || h.startsWith("forms:")) return {ms, mode: "forms", stem: "", term: "", tab: h.slice(6)};
  if (h === "style" || h.startsWith("style:")) return {ms, mode: "style", stem: "", term: "", item: h.slice(6)};
  if (h === "workflows" || h.startsWith("workflows:")) return {ms, mode: "workflows", stem: "", term: "", item: h.slice(10)};
  if (h === "boards" || h.startsWith("boards:")) return {ms, mode: "boards", stem: "", term: "", item: h.slice(7)};
  if (h === "comic" || h.startsWith("comic:")) return {ms, mode: "comic", stem: "", term: "", item: h.slice(6)};
  // #<manuscript>/<stem>[/<preview|take>:<id>]: the clip being listened to (listenPlace.ts).
  const {stem, clip} = parseChapterHash(h);
  return {ms, mode: "chapters", stem, term: "", clip};
};

export function App() {
  // The manuscript dropdown: every manuscript with an audio export. Nothing
  // loads until the choice is known, so no request goes to the wrong book.
  const [ms, setMs] = useState<string>("");
  const [manuscripts, setManuscripts] = useState<string[]>([]);
  // Comic series (a series.toml) have no audio export: they open on the
  // strip editor only (Comic.tsx), with no audiobook status behind them.
  const [comics, setComics] = useState<string[]>([]);
  const comicsRef = useRef<string[]>([]);
  useEffect(() => {
    request<{current: string; manuscripts: string[]; comics?: string[]}>("manuscripts", {})
      .then(r => {
        const asked = parseHash().ms;
        const pick = asked && r.manuscripts.includes(asked) ? asked : r.current;
        setManuscripts(r.manuscripts.includes(r.current) ? r.manuscripts : [r.current, ...r.manuscripts]);
        comicsRef.current = r.comics || [];
        setComics(r.comics || []);
        if ((r.comics || []).includes(pick)) setMode("comic");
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
  const [formsTab, setFormsTab] = useState<string>(parseHash().mode === "forms" ? parseHash().tab || "" : "");
  // The Narration tab names what is looked at: the hash.
  const [narTab, setNarTab] = useState<NarrationTab>(parseHash().mode === "narration" && parseHash().tab === "voices" ? "voices" : "chapters");
  const [runsItem, setRunsItem] = useState<string>(parseHash().mode === "runs" ? parseHash().item || "" : "");
  // The Style laws level (or essay) names what is looked at: it lives in the hash.
  const [styleLevel, setStyleLevel] = useState<string>(parseHash().mode === "style" ? parseHash().item || "" : "");
  // The Workflows essay, instance and step name what is looked at: the hash.
  const [wfItem, setWfItem] = useState<string>(parseHash().mode === "workflows" ? parseHash().item || "" : "");
  // The open board and its topic filter name what is looked at: the hash.
  const [boardItem, setBoardItem] = useState<string>(parseHash().mode === "boards" ? parseHash().item || "" : "");
  const [comicItem, setComicItem] = useState<string>(parseHash().mode === "comic" ? parseHash().item || "" : "");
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
  const [now, setNow] = useState<Clip | null>(null);
  const nowRef = useRef<Clip | null>(null);
  nowRef.current = now;
  // The clip named in the hash at load, put back once its chapter is drawn.
  const restoreClip = useRef<Clip | null>(parseHash().clip ?? null);
  // Whether the player is actually sounding (the selected clip can be paused).
  const [paused, setPaused] = useState(true);
  // A clip that did not load after a retry: said in the player, with Retry.
  const [stuck, setStuck] = useState<null | {source: Source; id: string; ordinal: number; why: string}>(null);
  const watch = useRef<() => void>(() => {});
  const tries = useRef(0);
  const retries = useRef(0);
  const lastSave = useRef(0);
  // Each load of the player; a play() answer from an older load is ignored.
  const loads = useRef(0);
  // The address of the recording in the player: a retake gives its
  // paragraph a new one, and the old recording is then never resumed.
  const loadedUrl = useRef("");
  const [continuous, setContinuous] = useState(true);
  // The reading list (readList.ts): the chapters to read through in order,
  // and whether reading through is on. Both are kept per manuscript in
  // browser storage. `carry` names the kind of clip to start once the next
  // chapter on the list has been drawn.
  const latestMsRef = useRef(ms);
  latestMsRef.current = ms;
  const [readList, setReadList] = useState<string[]>(() => loadList(ms));
  const [reading, setReading] = useState<boolean>(() => loadReading(ms));
  const [listOpen, setListOpen] = useState(false);
  const [listNote, setListNote] = useState("");
  const carry = useRef<Source | null>(null);
  const [carryTick, setCarryTick] = useState(0);
  useEffect(() => { setReadList(loadList(ms)); setReading(loadReading(ms)); setListNote(""); carry.current = null; }, [ms]);
  const changeList = useCallback((list: string[]) => { setReadList(list); saveList(latestMsRef.current, list); }, []);
  const setReadingOn = useCallback((on: boolean) => { setReading(on); saveReading(latestMsRef.current, on); }, []);
  const audioRef = useRef<HTMLAudioElement>(null);
  const busy = !!(status?.jobs.running || status?.jobs.queued.length);

  // The chapter currently selected. A status reply for any other stem (a poll
  // still in flight when the user switched chapters) is stale and dropped, so
  // the view never shows one chapter while actions target another.
  const latestStem = useRef(stem);
  const latestMs = useRef(ms);

  const load = useCallback(async (s: string) => {
    const m = latestMs.current;
    if (!m || comicsRef.current.includes(m)) return;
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
  // Back on Browse: the queue as it is now, not as it was at the last poll.
  useEffect(() => { if (mode === "chapters") void load(latestStem.current); }, [mode, load]);
  useEffect(() => {
    if (!ms) return;
    // Choices that survive a reload (author's rule 2026-11-21): the view and
    // its tab live in the URL; the last chapter per manuscript in storage.
    const rest = mode === "pron" ? (term ? `pron:${term}` : "pron") : mode === "devedit" ? mode
      : mode === "narration" ? (narTab === "voices" ? "narration:voices" : "narration")
      : mode === "forms" ? (formsTab ? `forms:${formsTab}` : "forms")
      : mode === "runs" ? (runsItem ? `runs:${runsItem}` : "runs")
      : mode === "style" ? (styleLevel ? `style:${styleLevel}` : "style")
      : mode === "workflows" ? (wfItem ? `workflows:${wfItem}` : "workflows")
      : mode === "boards" ? (boardItem ? `boards:${boardItem}` : "boards")
      : mode === "comic" ? (comicItem ? `comic:${comicItem}` : "comic") : chapterHash(stem, now);
    history.replaceState(null, "", `#${encodeURIComponent(ms)}/${rest}`);
    if (mode === "chapters" && stem) remember(`authorlm.lastStem.${ms}`, stem);
  }, [ms, stem, mode, term, formsTab, runsItem, styleLevel, wfItem, boardItem, comicItem, narTab, now]);
  const switchManuscript = useCallback((name: string) => {
    audioRef.current?.pause();
    setNow(null);
    setStatus(null);
    setError("");
    setManuscript(name);
    latestStem.current = "";
    setStem("");
    setRunsItem("");
    setBoardItem("");
    setStyleLevel("");
    setWfItem("");
    setComicItem("");
    if (comicsRef.current.includes(name)) setMode("comic");
    else setMode(m => m === "comic" ? "chapters" : m);
    setMs(name);
  }, []);
  const openWord = useCallback((t: string) => { setTerm(t); setMode("pron"); window.scrollTo({top: 0}); }, []);
  const openNarration = useCallback((t: NarrationTab) => { audioRef.current?.pause(); setSoundOpen(false); setNarTab(t); setMode("narration"); }, []);
  const openForms = useCallback(() => { setMode("forms"); window.scrollTo({top: 0}); }, []);
  // From an answer that staged a form: the Merge forms page on that file's tab.
  const openFormsFile = useCallback((file: string) => { if (file) setFormsTab(file); setMode("forms"); window.scrollTo({top: 0}); }, []);
  useEffect(() => {
    const t = setInterval(() => load(stem), busy ? 2000 : 10000);
    return () => clearInterval(t);
  }, [ms, stem, busy, load]);

  const act = useCallback(async (method: string, params: Record<string, unknown>) => {
    try { await request<Job>(method, params); setError(""); await load(stem); }
    catch (err) { setError((err as Error).message); }
  }, [stem, load]);

  // The Doc arrows show "…" from the tap until the page has the job back:
  // a push with nothing to send finishes before the next status read, so
  // the job alone never showed the arrow at work (owner's report
  // 2026-12-15: "The up arrow does not indicate work being done when it's
  // clicked"). At least SENDING_MS, so the tap is seen; the job's own line
  // under the bar then says what it did. A moment, not a choice: not kept.
  const [sending, setSending] = useState<"" | "push" | "pull">("");
  const docAct = useCallback(async (kind: "push" | "pull") => {
    setSending(kind);
    try { await Promise.all([act(kind, {stem}), new Promise(r => setTimeout(r, SENDING_MS))]); }
    finally { setSending(""); }
  }, [act, stem]);

  // An edited paragraph returns under a new id (the id hashes the text), so
  // the one playing, if it was edited, is gone: stop there rather than
  // jump to the top of the chapter.
  const onEdited = useCallback(async (id: string) => {
    setNow(cur => cur && cur.id === id ? null : cur);
    await load(stem);
  }, [stem, load]);

  // Comments on paragraphs, answered by an agent (ParaComments.tsx). An
  // answer that edits a paragraph reads the chapter again.
  const comments = useParaComments(ms, stem, mode === "chapters", () => { void load(latestStem.current); });

  // ------------------------------------------------------- playback
  const chapter = status?.chapter || null;
  const playable = useMemo(() => (chapter?.sections || []).filter(s => now ? (now.source === "preview" ? s.previewUrl : s.takeUrl) : false), [chapter, now]);

  // An open paragraph edit from before a reload, reopened on its card.
  const pendingDraft = useMemo(() => loadDraft(ms, stem), [ms, stem]);
  const draftFor = (id: string) => pendingDraft && pendingDraft.id === id ? pendingDraft : null;
  const onDraft = useCallback((d: Draft | null) => saveDraft(latestMs.current, latestStem.current, d), []);
  const chapterRef = useRef<Chapter | null>(null);
  chapterRef.current = chapter;

  // Load a clip into the player at `at` seconds and, unless `autoplay` is
  // false (a reload putting the place back), play it. `attempt` > 0 asks the
  // server again past any cached answer.
  const start = useCallback(function go(source: Source, sec: Section, opts: {at?: number; autoplay?: boolean; attempt?: number} = {}) {
    const url = source === "preview" ? sec.previewUrl : sec.takeUrl;
    const el = audioRef.current;
    if (!url || !el) return;
    watch.current();
    setStuck(null);
    setNow({source, id: sec.id});
    const load = ++loads.current;
    loadedUrl.current = url;
    el.src = opts.attempt ? retryUrl(url, opts.attempt) : url;
    seekWhenReady(el, opts.at ?? 0);
    if (opts.autoplay === false) return;
    el.play().catch((err: unknown) => {
      // A newer play() or step() swapped src while this load was pending: not a failure.
      if (err instanceof DOMException && err.name === "AbortError") return;
      // A newer load, or a failed load (the watchdog retries it and then
      // offers Retry): not this answer's to settle.
      if (load !== loads.current || el.error) return;
      watch.current();
      // Clear the playing state only if it still points at this clip.
      setNow(cur => cur && cur.id === sec.id && cur.source === source ? null : cur);
      setError(`Could not play ¶ ${sec.ordinal} ${source}: ${(err as Error).message}`);
    });
  }, []);

  // A clip that has not started (or stalls) for 25 s is asked for once more
  // from where it was; if that fails too, the player says so and offers
  // Retry, instead of spinning until the page is reloaded.
  const onStuck = useCallback((clip: Clip, why: string) => {
    const el = audioRef.current;
    const sec = chapterRef.current?.sections.find(s => s.id === clip.id);
    if (!el || !sec || nowRef.current?.id !== clip.id) return;
    const at = el.currentTime || loadTime(latestMs.current, latestStem.current, clip, loadedUrl.current);
    if (tries.current < 1) {
      tries.current += 1;
      start(clip.source, sec, {at, attempt: ++retries.current});
      return;
    }
    el.pause();
    setStuck({source: clip.source, id: clip.id, ordinal: sec.ordinal, why});
  }, [start]);

  // The page replaced a dead sound chain (audioRevive.ts): the player below
  // is a new element, so the clip that was playing starts again on it from
  // where it was kept.
  const audioEpoch = useAudioEpoch();
  useEffect(() => {
    if (audioEpoch === 0) return;
    const clip = nowRef.current;
    const sec = clip && chapterRef.current?.sections.find(s => s.id === clip.id);
    if (!clip || !sec) return;
    const url = (clip.source === "preview" ? sec.previewUrl : sec.takeUrl) || "";
    tries.current = 0;
    start(clip.source, sec, {at: loadTime(latestMs.current, latestStem.current, clip, url)});
  }, [audioEpoch, start]);

  const onAudioPlay = useCallback(() => {
    const el = audioRef.current;
    const clip = nowRef.current;
    setPaused(false);
    watch.current();
    if (el && clip) watch.current = watchLoad(el, why => onStuck(clip, why));
  }, [onStuck]);

  const keepTime = useCallback((force: boolean) => {
    const el = audioRef.current;
    const clip = nowRef.current;
    if (!el || !clip || (!force && Date.now() - lastSave.current < 2000)) return;
    lastSave.current = Date.now();
    saveTime(latestMs.current, latestStem.current, clip, el.currentTime, loadedUrl.current);
  }, []);

  // A tap on a clip's button: the clip already in the player pauses or
  // resumes where it was; any other starts where it was last left (the
  // start, unless it is the clip a reload put back).
  const play = useCallback((source: Source, sec: Section) => {
    const el = audioRef.current;
    const cur = nowRef.current;
    const url = (source === "preview" ? sec.previewUrl : sec.takeUrl) || "";
    const same = el && cur && cur.id === sec.id && cur.source === source && el.src && !stuck;
    if (same && !el.paused) { el.pause(); return; }
    if (same && loadedUrl.current === url) {
      tries.current = 0;
      void el.play().catch(() => {});
      return;
    }
    tries.current = 0;
    start(source, sec, {at: loadTime(latestMs.current, latestStem.current, {source, id: sec.id}, url)});
    document.getElementById(`card-${sec.id}`)?.scrollIntoView({block: "center", behavior: "smooth"});
  }, [start, stuck]);

  const step = useCallback((dir: 1 | -1) => {
    if (!now) return;
    const i = playable.findIndex(s => s.id === now.id);
    const next = playable[i + dir];
    if (next) {
      tries.current = 0;
      start(now.source, next);
      document.getElementById(`card-${next.id}`)?.scrollIntoView({block: "center", behavior: "smooth"});
    }
    else if (dir === 1 && reading && after(readList, stem)) {
      // The end of a chapter on the reading list: on to the next one. The
      // effect below starts its first clip once it is drawn.
      carry.current = now.source;
      setNow(null);
      setStem(after(readList, stem));
      window.scrollTo({top: 0});
    }
    else {
      if (dir === 1 && reading && readList.includes(stem)) { setReadingOn(false); setListNote("The reading list is finished."); }
      setNow(null);
    }
  }, [now, playable, start, reading, readList, stem, setReadingOn]);

  // Read from a chapter on the list: open it and start its first clip.
  const readFrom = useCallback((from: string) => {
    if (!from) return;
    audioRef.current?.pause();
    carry.current = nowRef.current?.source || "preview";
    setListNote("");
    setReadingOn(true);
    setContinuous(true);
    setNow(null);
    setStem(from);
    setMode("chapters");
    setCarryTick(t => t + 1);
    window.scrollTo({top: 0});
  }, [setReadingOn]);

  // The chapter the list moved to is drawn: start its first clip of the
  // kind that was playing (the free preview when it has no paid take, and
  // the other way round). A chapter with nothing to play is passed over.
  useEffect(() => {
    const source = carry.current;
    if (!source || mode !== "chapters" || !chapter || chapter.stem !== stem || !audioRef.current) return;
    carry.current = null;
    const has = (k: Source) => chapter.sections.find(x => k === "preview" ? x.previewUrl : x.takeUrl);
    const other: Source = source === "preview" ? "take" : "preview";
    const kind = has(source) ? source : has(other) ? other : null;
    if (kind) { tries.current = 0; start(kind, has(kind)!); return; }
    const next = after(readList, stem);
    if (next) { setListNote(`${chapter.title} has nothing to play yet; it was passed over.`); carry.current = source; setStem(next); }
    else { setReadingOn(false); setListNote(`${chapter.title} has nothing to play yet. The reading list is finished.`); }
  }, [chapter, stem, mode, start, readList, carryTick, setReadingOn]);

  // A reload puts the clip named in the hash back in the player, at the time
  // it was left, ready to resume (not playing: a phone plays only on a tap),
  // and scrolls to its paragraph.
  useEffect(() => {
    const want = restoreClip.current;
    if (!want || mode !== "chapters" || !chapter || chapter.stem !== stem || !audioRef.current) return;
    restoreClip.current = null;
    const sec = chapter.sections.find(x => x.id === want.id);
    if (!sec) return;
    start(want.source, sec, {at: loadTime(ms, stem, want, (want.source === "preview" ? sec.previewUrl : sec.takeUrl) || ""), autoplay: false});
    window.setTimeout(() => document.getElementById(`card-${sec.id}`)?.scrollIntoView({block: "center"}), 150);
  }, [chapter, stem, ms, mode, start]);

  // Nothing selected (another chapter, manuscript or preview voice): no
  // watchdog, and no "did not load" left over from the last clip.
  useEffect(() => { if (!now) { watch.current(); setStuck(null); } }, [now]);

  const onEnded = useCallback(() => {
    // A clip heard to the end starts from the top next time.
    const clip = nowRef.current;
    if (clip) saveTime(latestMs.current, latestStem.current, clip, 0, loadedUrl.current);
    if (continuous) step(1); else setNow(null);
  }, [continuous, step]);

  // Previews render on first request (about a second and a half), so while
  // one paragraph plays, ask for the next: walking on never waits.
  useEffect(() => {
    if (!now || now.source !== "preview" || !continuous) return;
    const i = playable.findIndex(s => s.id === now.id);
    const next = playable[i + 1]?.previewUrl;
    if (next) fetch(next, {method: "HEAD"}).catch(() => {});
  }, [now, playable, continuous]);

  // ------------------------------------------------------- render
  if (ms && comics.includes(ms)) return (
    <div className="page wide">
      <header>
        <div className="topbar">
          <img className="brand-icon" src="/icon-192.png" alt="AuthorLM" />
          <span className="view-pick" title="Comic strips">Strips</span>
          {manuscripts.length > 1 && <select className="ms-pick" value={ms} onChange={e => switchManuscript(e.target.value)} aria-label="Manuscript">
            {manuscripts.map(name => <option key={name} value={name}>{name}</option>)}
          </select>}
        </div>
      </header>
      <Comic key={ms} transport={comicTransport} manuscript={ms} stem={comicItem} onStem={s => { setComicItem(s); window.scrollTo({top: 0}); }} />
    </div>
  );
  if (error && !status) return <div className="boot bad">{error}</div>;
  if (!status) return <div className="boot">Opening {ms || "the audiobook"}…</div>;
  const {book, doc, account, jobs} = status;
  const stale = status.export;
  const refreshing = [jobs.running, ...jobs.queued].some(j => j && j.kind === "refresh");
  const pushing = sending === "push" || [jobs.running, ...jobs.queued].some(j => j && j.kind === "push");
  const pulling = sending === "pull" || [jobs.running, ...jobs.queued].some(j => j && j.kind === "pull");
  const docBusy = pushing || pulling;
  const cur = book.chapters.find(c => c.stem === stem);
  const placed = placeComments(comments, chapter && chapter.stem === stem ? chapter.sections.map(x => x.id) : []);

  return (
    <div className={(mode === "boards" && boardItem) || mode === "comic" ? "page wide" : "page"}>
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
              onClick={() => { setMenuOpen(false); setSoundOpen(o => !o); }}>
              {/* A bold white speaker drawn in SVG, not the 🔊 emoji: the emoji
                  rendered small and gray in a thin ring that the owner could
                  not make out on the purple bar (owner's ask 2026-12-06). */}
              <svg viewBox="0 0 24 24" width="28" height="28" aria-hidden="true">
                <path d="M3 9h4l5-4.5v15L7 15H3z" fill="currentColor" />
                <path d="M15.5 8.5a5 5 0 0 1 0 7M18.5 5.5a9 9 0 0 1 0 13" fill="none" stroke="currentColor" strokeWidth="2.6" strokeLinecap="round" />
              </svg>
            </button>
            {soundOpen && <>
              <div className="pop-backdrop" onClick={() => setSoundOpen(false)} />
              <div className="popover" role="dialog" aria-label="Voice and volume">
                {mode === "chapters" && <label className="pop-row"><span>Preview voice: free, this Mac</span><select className="voice-pick" value={status.previewVoice.current} aria-label="Preview voice"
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
                {mode === "chapters" && <button className="btn" onClick={() => openNarration("voices")}>🎙 Narration voices: paid, ElevenLabs</button>}
                {(mode === "forms" || mode === "devedit") && <label className="pop-row"><span>Listen voice</span><VoicePicker manuscript={ms} /></label>}
                {mode === "workflows" && <label className="pop-row"><span>Listen voice</span><WorkflowVoicePicker manuscript={ms} /></label>}
                {mode === "workflows" && <label className="pop-row"><span>Ping when ready</span><WorkflowPingPicker /></label>}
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
            {MODES.filter(([m]) => m !== "comic").map(([m, label, about]) => {
              const count = m === "forms" && formsSummary ? formsSummary.open - formsSummary.ruled : null;
              return <button key={m} role="menuitemradio" aria-checked={mode === m} className={`sheet-item${mode === m ? " on" : ""}`}
                onClick={() => { setMode(m); setMenuOpen(false); window.scrollTo({top: 0}); }}>
                <b>{label}{count !== null ? ` · ${count}` : ""}</b><span>{about}</span></button>;
            })}
            <a role="menuitem" className="sheet-item" href={`/try-text${location.hash}`}><b>Audition</b><span>Try things out: read pasted text aloud</span></a>
            <a role="menuitem" className="sheet-item" href={`/files/${encodeURIComponent(ms)}/`}><b>Files</b><span>Browse this manuscript's folder and play its audio</span></a>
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
          {chapter && <ParaNav count={chapter.sections.length} storeKey={`authorlm.para.${ms}.${stem}`} restore={!restoreClip.current} />}
          {stem && <>
            <button className="chip" onClick={() => void docAct("pull")} disabled={docBusy} aria-label="Pull from the Doc"
              title="Bring this chapter's tab down from the Google Doc">{pulling ? "…" : "⬇"}</button>
            <button className="chip" onClick={() => void docAct("push")} disabled={docBusy} aria-label="Push to the Doc"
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
      {mode === "comic" && <Comic key={ms} transport={comicTransport} manuscript={ms} stem={comicItem} onStem={s => { setComicItem(s); window.scrollTo({top: 0}); }} />}
      {mode === "boards" && <Boards key={ms} transport={boardsTransport} manuscript={ms} route={boardItem} onRoute={setBoardItem} />}
      {mode === "runs" && <FiltersLenses key={ms} transport={runsTransport} manuscript={ms} open={runsItem} onOpen={setRunsItem} />}
      {mode === "chapters" && <JobStrip jobs={jobs} held={status.held || []} onForms={openForms} onStop={() => act("stop", {})} />}
      {mode === "narration" && <Narration key={ms} manuscript={ms} tab={narTab} onTab={setNarTab}
        onChapter={s => { setNow(null); setStem(s); setMode("chapters"); window.scrollTo({top: 0}); }} />}
      {mode === "chapters" && <NarrationDoors key={`doors-${ms}`} onOpen={openNarration} />}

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

      {mode === "chapters" && chapter && chapter.stem === stem && comments.data?.stem === stem && <EarlierComments c={comments} threads={placed.earlier}
        orphanDraft={!!comments.draft && !placed.boxOn} onForms={openFormsFile} />}
      {mode === "chapters" && chapter && chapter.stem === stem && comments.data?.stem === stem && <DismissedComments c={comments} threads={placed.dismissed}
        sectionIds={chapter.sections.map(x => x.id)} onForms={openFormsFile} />}
      {mode === "chapters" && chapter && chapter.sections.map(sec => (
        <Card key={sec.id} sec={sec} stem={stem}
          commentCount={commentCount(placed.bySection[sec.id])}
          onComment={() => comments.open(sec.id)}
          below={<CardComments c={comments} id={sec.id} ordinal={sec.ordinal} threads={placed.bySection[sec.id] || []}
            boxOpen={placed.boxOn === sec.id} onForms={openFormsFile} />}
          retail={chapter.inRetailSample.includes(sec.id)}
          playing={now?.id === sec.id && !paused ? now.source : null}
          current={now?.id === sec.id}
          recording={recordingState(jobs, sec)}
          draft={draftFor(sec.id)} onDraft={onDraft}
          onPlay={play} onWord={openWord} onEdited={onEdited} onForms={openForms}
          onGenerate={() => act("generate", {stem, ids: [sec.id]})}
          onRetake={() => setConfirm({
            label: `Re-render ¶ ${sec.ordinal} — ${fmt(sec.characters)} characters? The current take is replaced.`,
            run: () => act("retake", {stem, ids: [sec.id]}),
          })} />
      ))}

      {mode === "chapters" && <footer className={now ? "player on" : "player"}>
        {listOpen && <ReadList chapters={book.chapters} list={readList.filter(s => book.chapters.some(c => c.stem === s))}
          reading={reading} current={stem} note={listNote} onList={changeList} onRead={readFrom}
          onStop={() => setReadingOn(false)} onClose={() => setListOpen(false)} />}
        <div className="player-row">
          <span className="now display">{now ? `¶ ${playable.find(s => s.id === now.id)?.ordinal ?? "?"} · ${now.source}${paused ? " · paused" : ""}` : "nothing playing"}</span>
          <button className="nav" onClick={() => step(-1)} disabled={!now} aria-label="Previous">⏮</button>
          <button className="nav" onClick={() => step(1)} disabled={!now} aria-label="Next">⏭</button>
          <button className={`chip${continuous ? " on" : ""}`} aria-pressed={continuous} onClick={() => setContinuous(!continuous)}>walk on</button>
          <button className={`chip${reading ? " on" : ""}`} aria-expanded={listOpen} onClick={() => setListOpen(!listOpen)}>
            {reading && readList.includes(stem) ? `list ${readList.indexOf(stem) + 1}/${readList.length}` : "list"}</button>
        </div>
        {stuck && <div className="player-stuck" role="alert">
          ¶ {stuck.ordinal} {stuck.source} did not load ({stuck.why}). The Mac may be busy or restarting.
          <button className="chip" onClick={() => {
            const sec = chapter?.sections.find(x => x.id === stuck.id);
            if (!sec) { setStuck(null); return; }
            tries.current = 0;
            start(stuck.source, sec, {at: loadTime(ms, stem, stuck), attempt: ++retries.current});
          }}>Retry</button>
        </div>}
        <audio key={audioEpoch} ref={audioRef} controls onEnded={onEnded} onPlay={onAudioPlay}
          onPlaying={() => { tries.current = 0; setStuck(null); }}
          onPause={() => { setPaused(true); keepTime(true); }}
          onTimeUpdate={() => keepTime(false)} />
      </footer>}
    </div>
  );
}

// A link to the Merge forms page, where the two versions of a tab are settled.
function FormsLink({href, onForms}: {href?: string; onForms: () => void}) {
  return <> <a href={href || "#"} onClick={e => { e.preventDefault(); onForms(); }}>Open Merge forms</a></>;
}
const jobName = (kind: string) => kind === "autopush" ? "push after edit" : kind;

function JobStrip({jobs, held, onForms, onStop}: {jobs: Status["jobs"]; held: Held[]; onForms: () => void; onStop: () => void}) {
  // A batch from the Narration view has its own strip; its jobs are not listed twice.
  const batch = jobs.batch?.active ? jobs.batch : null;
  const r = batch && jobs.running?.batch ? null : jobs.running;
  const queued = batch ? jobs.queued.filter(j => !j.batch) : jobs.queued;
  const last = jobs.recent[jobs.recent.length - 1];
  const notes = held.filter(h => !(last && last.held && last.message === h.message));
  if (!batch && !r && !queued.length && !last && !notes.length) return null;
  return (
    <div className="jobs">
      {batch && <BatchProgress batch={batch} onStop={onStop} />}
      {r && <div className="job running">
        {(r.kind === "generate" || r.kind === "retake") && <button className="btn retake" disabled={r.stop} title="Finishes the paragraph being read, keeps every finished one, and starts no other" onClick={onStop}>{r.stop ? "Stopping…" : "■ Stop"}</button>}
        <span className="spin" /> <b>{jobName(r.kind)}</b>{r.stem ? ` ${r.stem}` : ""}{r.of ? ` ${r.done}/${r.of}` : ""}{r.characters ? ` · ${fmt(r.characters)} chars` : ""}
        {r.message ? <span className="small"> — {r.message}</span> : null}
      </div>}
      {queued.length > 0 && <div className="job small">{queued.length} queued: {queued.map(j => `${jobName(j.kind)}${j.ordinals ? " ¶ " + j.ordinals.join(",") : ""}`).join(" · ")}</div>}
      {!r && !batch && last && <div className={`job small ${last.state === "failed" ? "bad" : last.held ? "warn" : "ok"}`}>
        {jobName(last.kind)}{last.stem ? ` ${last.stem}` : ""}{last.ordinals ? ` ¶ ${last.ordinals.join(",")}` : ""}: {last.message} ({when(last.finishedAt)})
        {last.link && <FormsLink href={last.link} onForms={onForms} />}
      </div>}
      {notes.map(h => <div key={h.file} className="job small warn">{h.message}<FormsLink onForms={onForms} /></div>)}
    </div>
  );
}

function ChapterBar({chapter, onGenerateAll, onStitch}: {chapter: Chapter; onGenerateAll: () => void; onStitch: () => void}) {
  const audioEpoch = useAudioEpoch();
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
      {chapter.stitchedUrl && <div className="stitched-row"><audio key={audioEpoch} className="stitched" controls preload="none" src={chapter.stitchedUrl} />
        <a className="pill" href={`${chapter.stitchedUrl}&download=1`} download>⤓ Download</a></div>}
    </div>
  );
}

interface SourceBlock { file: string; line: number; markdown: string; warning?: string; link?: string; }

function Card({sec, stem, retail, playing, current, draft, onDraft, onPlay, onWord, onEdited, onForms, onGenerate, onRetake, recording, commentCount, onComment, below}: {
  sec: Section; stem: string; retail: boolean; playing: Source | null; current: boolean;
  // Comments on this paragraph (ParaComments.tsx): how many it has, the
  // button that opens the box, and the threads and box painted under the card.
  commentCount: number; onComment: () => void; below: ReactNode;
  draft: Draft | null; onDraft: (d: Draft | null) => void;
  onPlay: (s: Source, sec: Section) => void; onWord: (term: string) => void; onEdited: (id: string) => Promise<void>;
  onForms: () => void;
  onGenerate: () => void; onRetake: () => void;
  recording: "now" | "waiting" | null;
}) {
  const badge = sec.kind === "heading" ? `H${sec.level ?? ""}` : "¶";
  // Editing on the spot (2026-10-26): the box holds the paragraph's markdown
  // as it is in the file; Save writes it back and the server re-exports, so
  // the card comes back under a new id with nothing rendered.
  const [edit, setEdit] = useState<null | {where: string; text: string; warning?: string; link?: string}>(null);
  const [saving, setSaving] = useState<"" | "opening" | "saving">("");
  const [editError, setEditError] = useState("");
  // The edit box's text and cursor are kept as they change (listenPlace.ts),
  // so a reload reopens the box with them; Save or Cancel clears them.
  const box = useRef<HTMLTextAreaElement>(null);
  const caretAt = useRef<number | null>(null);
  const keep = (text: string) => onDraft({id: sec.id, text, caret: box.current?.selectionStart ?? text.length});
  const openEdit = async (from?: Draft) => {
    setSaving("opening"); setEditError("");
    try {
      const src = await request<SourceBlock>("source", {stem, id: sec.id});
      const text = from ? from.text : src.markdown;
      caretAt.current = from ? from.caret : null;
      setEdit({where: `${src.file}:${src.line}`, text, warning: src.warning, link: src.link});
      if (!from) onDraft({id: sec.id, text, caret: text.length});
    } catch (err) { setEditError((err as Error).message); }
    setSaving("");
  };
  const reopened = useRef(false);
  useEffect(() => {
    if (!draft || reopened.current) return;
    reopened.current = true;
    void openEdit(draft);
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [draft]);
  // A tap or arrow key moves the cursor without changing the text: kept
  // too. Native events, since React's onSelect misses a moved cursor.
  const editing = !!edit;
  useEffect(() => {
    const el = box.current;
    if (!editing || !el) return;
    const on = () => { if (document.activeElement === el) keep(el.value); };
    const kinds = ["select", "keyup", "mouseup", "touchend"];
    kinds.forEach(k => el.addEventListener(k, on));
    document.addEventListener("selectionchange", on);
    return () => { kinds.forEach(k => el.removeEventListener(k, on)); document.removeEventListener("selectionchange", on); };
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [editing]);
  useEffect(() => {
    const el = box.current;
    if (!edit || !el || caretAt.current === null) return;
    const at = caretAt.current;
    caretAt.current = null;
    el.focus();
    el.setSelectionRange(at, at);
  }, [edit]);
  const save = async () => {
    if (!edit) return;
    setSaving("saving"); setEditError("");
    try {
      const r = await request<{changed: boolean}>("edit", {stem, id: sec.id, markdown: edit.text});
      setEdit(null);
      onDraft(null);
      setSaving("");
      // The card remounts under the paragraph's new id once the refresh
      // lands; there is nothing to say on this one.
      if (r.changed) await onEdited(sec.id);
    } catch (err) { setEditError((err as Error).message); setSaving(""); }
  };
  const cancel = () => { setEdit(null); setEditError(""); onDraft(null); };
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
    <article id={`card-${sec.id}`} className={`card${playing || current ? " playing" : ""}${sec.take ? " done" : ""}`}>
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
      <p className="text" onDoubleClick={() => void openEdit()} title="Double-tap to edit">{sec.text}</p>
      {editError && !edit && <div className="moved bad-note">{editError}</div>}
      {edit && <div className="overlay" onClick={e => { if (e.target === e.currentTarget) void save(); }}>
        <div className="overlay-box" role="dialog" aria-modal="true" aria-label={`Edit ¶ ${sec.ordinal}`}>
          <div className="overlay-head">
            <span className="display">Edit ¶ {sec.ordinal}</span>
            <span className="where">{edit.where}</span>
            <button className="close" onClick={() => void save()} disabled={saving === "saving"} aria-label="Save and close">✕</button>
          </div>
          {edit.warning && <div className="moved">{edit.warning}<FormsLink href={edit.link} onForms={() => { cancel(); onForms(); }} /></div>}
          <textarea ref={box} className="markdown" value={edit.text}
            onChange={e => { setEdit({...edit, text: e.target.value}); keep(e.target.value); }}
            onSelect={e => keep(e.currentTarget.value)} aria-label={`Markdown of ¶ ${sec.ordinal}`} autoFocus />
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
        {!edit && <button className="btn plain" onClick={() => void openEdit()} disabled={saving === "opening"}>{saving === "opening" ? "…" : "✎ Edit"}</button>}
        <button className="btn plain" onClick={onComment} title="A comment or a question on this paragraph, answered by an agent">💬 Comment{commentCount ? ` · ${commentCount}` : ""}</button>
        {sec.previewUrl && <button className={`btn preview${playing === "preview" ? " on" : ""}`} onClick={() => onPlay("preview", sec)}>{playing === "preview" ? "◼" : "▶"} Preview</button>}
        {sec.takeUrl && <button className={`btn take${playing === "take" ? " on" : ""}`} disabled={!!recording && playing !== "take"}
          title={recording ? "A new take is on its way; this plays it as soon as it is here" : undefined} onClick={() => onPlay("take", sec)}>{playing === "take" ? "◼" : "▶"} Take</button>}
        {recording
          ? <button className="btn retake" disabled>{recording === "now" ? "● Recording…" : "● Waiting to record"}</button>
          : sec.take
          ? <button className="btn retake" onClick={onRetake}>↺ Retake · {fmt(sec.characters)}</button>
          : <button className="btn gen" onClick={onGenerate}>✦ Generate · {fmt(sec.characters)}</button>}
      </div>
      {below}
    </article>
  );
}

// Whether a paid job is recording this paragraph now or will: until it is
// done, its Take button would play the recording being replaced.
function recordingState(jobs: Status["jobs"], sec: Section): "now" | "waiting" | null {
  const waits = (j: Job, from: number) => (j.kind === "retake" || (j.kind === "generate" && !sec.take))
    && (j.ids || []).indexOf(sec.id) >= from;
  const r = jobs.running;
  if (r && waits(r, r.kind === "retake" ? r.done : 0)) return r.of === 1 || r.ids?.[r.done] === sec.id ? "now" : "waiting";
  return jobs.queued.some(j => waits(j, 0)) ? "waiting" : null;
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
