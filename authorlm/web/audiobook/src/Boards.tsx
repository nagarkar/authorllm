import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type { Transport } from "./transport";
import { recall, remember } from "./remember";

// Mirrors boards.dispatch (authorlm/boards.py): merge boards. A board sets one
// essay's current text beside one or two past versions of it, paragraph by
// paragraph. After "Match topics" (one billed model call, run on the server in
// the background) each paragraph is green (a topic also in another version),
// blue (only in this version) or plain (not classified). Ticking a paragraph
// marks it done in the workspace database; runs of done paragraphs fold into
// one closed card.
//
// Where each choice lives (owner's rule 2026-11-21, "each choice I make …
// survives a reload"):
// - the manuscript, the open board and the topic filter → the URL hash
//   (#<ms>/boards:<board>[/<topic>]), since they name what is looked at (App.tsx
//   writes it);
// - the colour filter and Hide done → localStorage per manuscript (personal
//   settings);
// - which closed cards are open → localStorage per board, as member ids, so a
//   card stays open when a tick joins it or an untick splits it;
// - the scroll position → localStorage per board (a place in a long list);
// - a half-made new board (essay and days) → localStorage per manuscript;
// - done marks → the workspace database, so they follow the owner between
//   phone and desktop.

interface Para { id: string; head?: boolean; k?: string; h?: string; x: string; tp?: string[]; in?: string[]; c?: "g" | "b" | "n"; }
interface Unit { key: string; label: string; paras: Para[]; }
interface Estimate { model: string; paragraphs: number; usd: number | null; line_usd: number; over_line: boolean; }
interface Match { state: string; error: string; started_at: string | null; matched_at: string | null; model: string; cost_usd: number | null; }
interface Board {
  id: string; file: string; title: string; created_at: string;
  versions: { key: string; label: string; as_of: string; file: string; version_no: number | null }[];
  units: Unit[]; topics: Record<string, string>; missing: string[]; done: string[];
  match: Match; estimate: Estimate;
}
interface Summary { id: string; file: string; title: string; created_at: string; versions: string[]; state: string; topics: number; total: number; handled: number; }
interface Essay { file: string; title: string; depth: number; }
interface Day { as_of: string; version_no: number; recorded_at: string; words: number; same_as_now: boolean; }
interface Resolved { as_of: string; version_no: number; recorded_at: string; found: boolean; file: string | null; words: number; book?: string[]; matches?: { file: string; heading: string }[]; }
interface Pick { as_of: string; file?: string; other?: boolean; }

type Show = "all" | "b" | "g" | "open" | "nt";
const SHOWS: [Show, string][] = [
  ["all", "All colours"], ["b", "Blue only (new here)"], ["g", "Green only (shared)"],
  ["open", "Not done"], ["nt", "Older text not in today"],
];
const key = (ms: string, what: string) => `authorlm.boards.${ms}.${what}`;
const loadJSON = <T,>(k: string, fallback: T): T => { try { const v = recall(k); return v ? JSON.parse(v) as T : fallback; } catch { return fallback; } };
const fmt = (n: number) => n.toLocaleString();
const usd = (n: number | null | undefined) => n == null ? "unpriced" : `$${n.toFixed(2)}`;
const dayLabel = (iso: string) => {
  const d = new Date(`${iso}T12:00:00`);
  return isNaN(d.getTime()) ? iso : d.toLocaleDateString(undefined, {day: "numeric", month: "short", year: "numeric"});
};
const shortLabel = (label: string) => label.split(" (")[0];
const esc = (s: string) => s.replace(/[&<>"']/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]!));
// Bold, italic and footnote marks only: what the copy handler keeps.
const md = (s: string) => esc(s)
  .replace(/\*\*(.+?)\*\*/g, "<b>$1</b>")
  .replace(/(^|[^*])\*(?!\s)(.+?)\*(?!\*)/g, "$1<i>$2</i>")
  .replace(/\[\^([^\]]+)\]/g, "<sup>$1</sup>")
  .replace(/\n/g, "<br>");

export function Boards({transport, manuscript, route, onRoute}: {
  transport: Transport; manuscript: string; route: string; onRoute: (route: string) => void;
}) {
  const [boardId, topic] = route.split("/");
  const [list, setList] = useState<Summary[] | null>(null);
  const [error, setError] = useState("");
  const loadList = useCallback(() => transport.request<Summary[]>("list", {})
    .then(setList).catch(e => setError((e as Error).message)), [transport]);
  useEffect(() => { void loadList(); }, [loadList, boardId]);

  return <div className="boards">
    {error && <div className="status bad">{error}</div>}
    {boardId
      ? <BoardView key={boardId} transport={transport} manuscript={manuscript} boardId={boardId} topic={topic || ""}
          list={list || []} onRoute={onRoute} onChanged={loadList} />
      : <BoardList transport={transport} manuscript={manuscript} list={list} onRoute={onRoute} onChanged={loadList} />}
  </div>;
}

function BoardList({transport, manuscript, list, onRoute, onChanged}: {
  transport: Transport; manuscript: string; list: Summary[] | null; onRoute: (r: string) => void; onChanged: () => void;
}) {
  return <div className="boards-list">
    <NewBoard transport={transport} manuscript={manuscript} onMade={id => { onChanged(); onRoute(id); }} />
    {list === null ? <div className="boot">Loading boards…</div>
      : list.length === 0 ? <div className="card empty-note">No boards yet. Make one above: pick an essay and one or two past days.</div>
      : list.map(b => <button key={b.id} className="card board-card" onClick={() => { onRoute(b.id); window.scrollTo({top: 0}); }}>
          <b className="display">{b.title}</b>
          <span className="muted">{b.versions.join(" · ")}</span>
          <span className="muted">
            {b.state === "running" ? "Matching topics…" : b.state === "failed" ? "Topic match failed" : b.topics ? `${b.topics} topics` : "Topics not matched yet"}
            {" · "}{b.handled} of {b.total} handled
          </span>
        </button>)}
  </div>;
}

function NewBoard({transport, manuscript, onMade}: { transport: Transport; manuscript: string; onMade: (id: string) => void; }) {
  const draftKey = key(manuscript, "draft");
  const draft = loadJSON<{file: string; picks: Pick[]}>(draftKey, {file: "", picks: [{as_of: ""}, {as_of: ""}]});
  const [essays, setEssays] = useState<Essay[]>([]);
  const [file, setFile] = useState(draft.file);
  const [picks, setPicks] = useState<Pick[]>(draft.picks.length === 2 ? draft.picks : [{as_of: ""}, {as_of: ""}]);
  const [days, setDays] = useState<Day[]>([]);
  const [resolved, setResolved] = useState<(Resolved | null)[]>([null, null]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  useEffect(() => remember(draftKey, JSON.stringify({file, picks})), [draftKey, file, picks]);
  useEffect(() => { transport.request<Essay[]>("essays", {}).then(setEssays).catch(e => setError((e as Error).message)); }, [transport]);
  useEffect(() => {
    setDays([]);
    if (!file) return;
    transport.request<Day[]>("history", {file}).then(setDays).catch(e => setError((e as Error).message));
  }, [transport, file]);
  // What each picked day holds: the version, or that the essay was not in it.
  useEffect(() => {
    let live = true;
    Promise.all(picks.map(p => file && /^\d{4}-\d{2}-\d{2}$/.test(p.as_of)
      ? transport.request<Resolved>("resolve", {file, as_of: p.as_of, past_file: p.file || null}).catch(e => ({error: (e as Error).message}) as unknown as Resolved)
      : Promise.resolve(null)))
      .then(r => { if (live) setResolved(r); });
    return () => { live = false; };
  }, [transport, file, picks]);
  const setPick = (i: number, p: Pick) => setPicks(ps => ps.map((x, j) => j === i ? p : x));
  const ready = file && picks.some(p => p.as_of) && picks.every((p, i) => !p.as_of || resolved[i]?.found);
  const make = async () => {
    setBusy(true); setError("");
    try {
      const out = await transport.request<{id: string}>("create", {file, versions: picks.filter(p => p.as_of).map(p => ({as_of: p.as_of, file: p.file || null}))});
      setPicks([{as_of: ""}, {as_of: ""}]);
      onMade(out.id);
    } catch (e) { setError((e as Error).message); }
    setBusy(false);
  };
  return <div className="card new-board">
    <b className="display">New board</b>
    <label className="field"><span>Essay</span>
      <select value={file} onChange={e => { setFile(e.target.value); setPicks([{as_of: ""}, {as_of: ""}]); }} aria-label="Essay">
        <option value="">Pick an essay…</option>
        {essays.map(e => <option key={e.file} value={e.file}>{"  ".repeat(e.depth)}{e.title}</option>)}
      </select>
    </label>
    {file && picks.map((p, i) => {
      const r = resolved[i] as (Resolved & {error?: string}) | null;
      return <div key={i} className="field">
        <span>{i === 0 ? "Compare with" : "And (optional)"}</span>
        <select value={p.other ? "other" : p.as_of} aria-label={`Past version ${i + 1}`}
          onChange={e => setPick(i, e.target.value === "other" ? {as_of: "", other: true} : {as_of: e.target.value})}>
          <option value="">{i === 0 ? "Pick a past day…" : "None"}</option>
          {days.map(d => <option key={d.as_of} value={d.as_of} disabled={d.same_as_now}>
            {dayLabel(d.as_of)} · {fmt(d.words)} words{d.same_as_now ? " (same as now)" : ""}</option>)}
          <option value="other">Another day…</option>
        </select>
        {p.other && <input type="date" value={p.as_of} aria-label="Day" onChange={e => setPick(i, {as_of: e.target.value, other: true})} />}
        {r && (r.error ? <span className="bad small">{r.error}</span>
          : r.found ? <span className="muted small">Version {r.version_no}, recorded {dayLabel(r.recorded_at.slice(0, 10))}{r.file !== file ? ` as ${r.file}` : ""} · {fmt(r.words)} words</span>
          : <>
              <span className="warn small">{file} is not in the version of {dayLabel(r.as_of)}. Pick the file it was in then:</span>
              <select value={p.file || ""} aria-label="File then" onChange={e => setPick(i, {...p, file: e.target.value})}>
                <option value="">Pick a file…</option>
                {[...(r.matches || []).map(m => m.file), ...(r.book || [])].filter((f, j, a) => a.indexOf(f) === j)
                  .map(f => <option key={f} value={f}>{f}{(r.matches || []).some(m => m.file === f) ? " (likely)" : ""}</option>)}
              </select>
            </>)}
      </div>;
    })}
    {error && <div className="bad small">{error}</div>}
    <button className="btn take" disabled={!ready || busy} onClick={make}>{busy ? "Making…" : "Make board"}</button>
  </div>;
}

function BoardView({transport, manuscript, boardId, topic, list, onRoute, onChanged}: {
  transport: Transport; manuscript: string; boardId: string; topic: string; list: Summary[];
  onRoute: (r: string) => void; onChanged: () => void;
}) {
  const [board, setBoard] = useState<Board | null>(null);
  const [error, setError] = useState("");
  const [save, setSave] = useState("");
  const [confirm, setConfirm] = useState<Estimate | null>(null);
  const [done, setDone] = useState<Set<string>>(new Set());
  const [show, setShow] = useState<Show>(() => (recall(key(manuscript, "show")) as Show) || "all");
  const [hide, setHide] = useState(() => recall(key(manuscript, "hide")) === "1");
  const runsKey = `authorlm.boards.runs.${boardId}`;
  const [runsOpen, setRunsOpen] = useState<Set<string>>(() => new Set(loadJSON<string[]>(runsKey, [])));
  useEffect(() => remember(key(manuscript, "show"), show === "all" ? "" : show), [manuscript, show]);
  useEffect(() => remember(key(manuscript, "hide"), hide ? "1" : ""), [manuscript, hide]);
  useEffect(() => remember(runsKey, runsOpen.size ? JSON.stringify([...runsOpen]) : ""), [runsKey, runsOpen]);
  const cols = useRef<HTMLDivElement>(null);

  const load = useCallback(() => transport.request<Board>("get", {board: boardId})
    .then(b => { setBoard(b); setDone(new Set(b.done)); setError(""); })
    .catch(e => setError((e as Error).message)), [transport, boardId]);
  useEffect(() => { void load(); }, [load]);
  // Done marks follow the owner between devices: read again when the page
  // comes back to the front.
  useEffect(() => {
    const onVisible = () => { if (document.visibilityState === "visible") void load(); };
    document.addEventListener("visibilitychange", onVisible);
    return () => document.removeEventListener("visibilitychange", onVisible);
  }, [load]);
  // A running match: poll until it ends.
  const running = board?.match.state === "running";
  useEffect(() => {
    if (!running) return;
    const timer = window.setInterval(() => { void load(); }, 3000);
    return () => { window.clearInterval(timer); onChanged(); };
  }, [running, load, onChanged]);
  const [, tick] = useState(0);
  useEffect(() => {
    if (!running) return;
    const timer = window.setInterval(() => tick(n => n + 1), 1000);
    return () => window.clearInterval(timer);
  }, [running]);

  // The scroll position, per board, restored once the board is drawn.
  const restored = useRef(false);
  useEffect(() => {
    if (!board || restored.current) return;
    restored.current = true;
    const y = Number(recall(`authorlm.boards.scroll.${boardId}`) || 0);
    if (y > 0) requestAnimationFrame(() => window.scrollTo({top: y}));
  }, [board, boardId]);
  useEffect(() => {
    let timer = 0;
    const onScroll = () => {
      window.clearTimeout(timer);
      timer = window.setTimeout(() => remember(`authorlm.boards.scroll.${boardId}`, String(Math.round(window.scrollY))), 300);
    };
    window.addEventListener("scroll", onScroll, {passive: true});
    return () => { window.removeEventListener("scroll", onScroll); window.clearTimeout(timer); };
  }, [boardId]);

  // Column headings stick under the page's own header, whatever its height.
  useEffect(() => {
    const set = () => {
      const h = document.querySelector("header")?.getBoundingClientRect().height || 64;
      document.documentElement.style.setProperty("--board-hh", `${Math.round(h)}px`);
    };
    set();
    window.addEventListener("resize", set);
    return () => window.removeEventListener("resize", set);
  }, [board]);

  // Copy hands the Doc bare text: headings and paragraphs with bold, italic
  // and footnote marks only. No colours, fonts or backgrounds, and no topic
  // labels, so a paste takes the Doc's own Normal text style.
  useEffect(() => {
    const keep: Record<string, string> = {B: "b", STRONG: "b", I: "i", EM: "i", SUP: "sup", SUB: "sub", BR: "br"};
    const inline = (n: Node): {h: string; t: string} => {
      let h = "", t = "";
      n.childNodes.forEach(c => {
        if (c.nodeType === 3) { const v = c.nodeValue || ""; h += v.replace(/&/g, "&amp;").replace(/</g, "&lt;"); t += v; return; }
        if (c.nodeType !== 1) return;
        const k = keep[(c as Element).tagName];
        if (k === "br") { h += "<br>"; t += "\n"; return; }
        const r = inline(c);
        h += k ? `<${k}>${r.h}</${k}>` : r.h; t += r.t;
      });
      return {h, t};
    };
    const onCopy = (e: ClipboardEvent) => {
      const s = getSelection(); const box = cols.current;
      if (!s || !s.rangeCount || s.isCollapsed || !box || !e.clipboardData) return;
      const r = s.getRangeAt(0);
      if (!box.contains(r.commonAncestorContainer) && !r.intersectsNode(box)) return;
      const els = [...box.querySelectorAll("h3,.tx")].filter(el => r.intersectsNode(el) && !el.closest("details.run:not([open])"));
      const H: string[] = [], T: string[] = [];
      for (const el of els) {
        const sub = document.createRange(); sub.selectNodeContents(el);
        if (el.contains(r.startContainer)) sub.setStart(r.startContainer, r.startOffset);
        if (el.contains(r.endContainer)) sub.setEnd(r.endContainer, r.endOffset);
        const div = document.createElement("div"); div.appendChild(sub.cloneContents());
        const {h, t} = inline(div); if (!t.trim()) continue;
        const tag = el.tagName === "H3" ? "h3" : "p";
        H.push(`<${tag}>${h.trim()}</${tag}>`); T.push(t.trim());
      }
      if (!T.length) return;
      e.clipboardData.setData("text/html", `<meta charset="utf-8">${H.join("")}`);
      e.clipboardData.setData("text/plain", T.join("\n\n"));
      e.preventDefault();
    };
    document.addEventListener("copy", onCopy);
    return () => document.removeEventListener("copy", onCopy);
  }, []);

  const [starting, setStarting] = useState(false);
  const match = async (confirmed: boolean) => {
    if (starting) return;
    setConfirm(null); setError(""); setStarting(true);
    try {
      const out = await transport.request<{state: string; needs_confirm?: boolean; estimate?: Estimate}>("match", {board: boardId, confirm: confirmed});
      if (out.needs_confirm && out.estimate) { setConfirm(out.estimate); return; }
      await load();
    } catch (e) { setError((e as Error).message); }
    finally { setStarting(false); }
  };
  const mark = async (id: string, on: boolean) => {
    setDone(d => { const n = new Set(d); if (on) n.add(id); else n.delete(id); return n; });
    setSave("saving…");
    try {
      const out = await transport.request<{done: string[]}>("mark", {board: boardId, para: id, done: on});
      setDone(new Set(out.done)); setSave("saved"); onChanged();
    } catch (e) {
      // Put the box back as it was: a tick the database does not hold
      // would not be there on another device.
      setDone(d => { const n = new Set(d); if (on) n.delete(id); else n.add(id); return n; });
      setSave(`not saved: ${(e as Error).message}`);
    }
  };
  const removeBoard = async () => {
    if (!board || !window.confirm(`Remove the board for ${board.title}? Its done marks go with it from the list.`)) return;
    try { await transport.request("remove", {board: boardId}); onChanged(); onRoute(""); }
    catch (e) { setError((e as Error).message); }
  };

  const counts = useMemo(() => {
    let n = 0, d = 0;
    const matched = board ? Object.keys(board.topics).length > 0 : false;
    for (const u of board?.units || []) for (const p of u.paras)
      if (!p.head && (matched ? p.c !== "n" : p.k !== "tag")) { n++; if (done.has(p.id)) d++; }
    return {n, d};
  }, [board, done]);

  if (!board) return <div className="boards-list">{error ? <div className="status bad">{error}</div> : <div className="boot">Loading the board…</div>}
    <button className="btn" onClick={() => onRoute("")}>← All boards</button></div>;

  const matched = Object.keys(board.topics).length > 0;
  // What counts as work: coloured paragraphs, or before a match every one
  // but tags (the same rule as the handled count).
  const isWork = (p: Para) => matched ? p.c !== "n" : p.k !== "tag";
  const labelOf = Object.fromEntries(board.versions.map(v => [v.key, shortLabel(v.label)]));
  const visible = (p: Para, unit: string) => {
    if (topic && !(p.tp || []).includes(topic)) return false;
    if (show === "b") return p.c === "b";
    if (show === "g") return p.c === "g";
    if (show === "open") return !done.has(p.id) && isWork(p);
    if (show === "nt") return p.c !== "n" && unit !== "t" && !(p.in || []).includes("t");
    return true;
  };
  const toggleRun = (ids: string[], open: boolean) => setRunsOpen(s => {
    const n = new Set(s); for (const i of ids) { if (open) n.add(i); else n.delete(i); } return n;
  });
  const m = board.match;
  const elapsed = m.started_at ? Math.max(0, Math.round((Date.now() - new Date(m.started_at).getTime()) / 1000)) : 0;

  const column = (u: Unit) => {
    const out: JSX.Element[] = [];
    let pend: Para | null = null;
    // A section heading that went into a closed card is shown again above
    // the section's first open paragraph, so open text never loses its heading.
    let folded: Para | null = null;
    let run: {ids: string[]; heads: string[]; cards: JSX.Element[]} | null = null;
    let any = false;
    const flush = () => {
      if (!run) return;
      const r = run; run = null;
      const n = r.ids.length, open = r.ids.some(i => runsOpen.has(i));
      out.push(<details key={`run-${r.ids[0]}`} className="run" open={open}
        onToggle={e => { const o = (e.currentTarget as HTMLDetailsElement).open; if (o !== open) toggleRun(r.ids, o); }}>
        <summary>{n} closed paragraph{n > 1 ? "s" : ""}{r.heads.length ? " · " + r.heads.join(" · ") : ""}</summary>
        {r.cards}
      </details>);
    };
    for (const p of u.paras) {
      if (p.head) { pend = p; continue; }
      if (!visible(p, u.key)) continue;
      const isDone = done.has(p.id);
      let hh: JSX.Element | null = null;
      if (pend) {
        const t = pend.x.replace(/^#+\s*/, "");
        hh = <h3 key={`h-${pend.id}`} dangerouslySetInnerHTML={{__html: md(t)}} />;
        if (isDone) { run = run || {ids: [], heads: [], cards: []}; run.heads.push(t.replace(/\*+/g, "")); folded = pend; }
        else folded = null;
        pend = null;
      } else if (!isDone && folded) {
        const t = folded.x.replace(/^#+\s*/, "");
        hh = <h3 key={`h-${folded.id}-again`} dangerouslySetInnerHTML={{__html: md(t)}} />;
        folded = null;
      }
      if (!isDone) flush();
      any = true;
      const others = (p.in || []).map(o => labelOf[o]).join(", ");
      const lab = p.c === "g" ? <span className="g">Also in {others}</span> : p.c === "b" ? <span className="b">Only here</span> : <>Not classified</>;
      const card = <div key={p.id} className={`para ${p.c || "n"} ${p.k || ""} ${isDone ? "done" : ""}`}>
        <input type="checkbox" aria-label="Handled" checked={isDone} onChange={e => mark(p.id, e.target.checked)} />
        <div>
          <div className="topic-line">
            {(p.tp || []).map((t, i) => <span key={t}>{i > 0 && " · "}<a role="button" tabIndex={0}
              onClick={() => { onRoute(`${boardId}/${t}`); window.scrollTo({top: 0}); }}
              onKeyDown={e => { if (e.key === "Enter") { onRoute(`${boardId}/${t}`); window.scrollTo({top: 0}); } }}>{board.topics[t] || t}</a></span>)}
            {(p.tp || []).length > 0 && " — "}{lab}
          </div>
          <div className="tx" dangerouslySetInnerHTML={{__html: md(p.x)}} />
        </div>
      </div>;
      if (isDone) { run = run || {ids: [], heads: [], cards: []}; if (hh) run.cards.push(hh); run.ids.push(p.id); run.cards.push(card); }
      else { if (hh) out.push(hh); out.push(card); }
    }
    flush();
    return <section key={u.key} className="col">
      <div className="vh"><span>{u.label}</span><span>{u.paras.filter(p => !p.head).length} ¶</span></div>
      {any ? out : <div className="empty-note">Nothing here for this filter.</div>}
    </section>;
  };

  return <div className={`board${hide ? " hide-done" : ""}`}>
    <div className="board-tools">
      <button className="btn" onClick={() => onRoute("")}>← Boards</button>
      <select value={boardId} aria-label="Board" onChange={e => { onRoute(e.target.value); window.scrollTo({top: 0}); }}>
        {(list.some(b => b.id === boardId) ? list : [{id: boardId, title: board.title, total: 0, handled: 0} as Summary, ...list])
          .map(b => <option key={b.id} value={b.id}>{b.title} — {b.total - b.handled} open</option>)}
      </select>
      <button className="btn" aria-pressed={hide} onClick={() => setHide(h => !h)} title="Hide the closed-paragraph cards entirely">Hide done</button>
      <select value={show} aria-label="Show" onChange={e => setShow(e.target.value as Show)}>
        {SHOWS.map(([v, l]) => <option key={v} value={v}>{l}</option>)}
      </select>
      <span className="muted small">{counts.d} of {counts.n} handled{save ? ` · ${save}` : ""}</span>
    </div>
    <div className="board-match">
      {m.state === "running"
        ? <span><span className="spin" /> Matching topics with {board.estimate.model} … {elapsed}s (usually one to three minutes)</span>
        : <>
            <button className="btn take" disabled={starting} onClick={() => match(false)}>
              {m.state === "done" ? "Match topics again" : "Match topics"} · about {usd(board.estimate.usd)}
            </button>
            <span className="muted small">
              {board.estimate.paragraphs} paragraphs, {board.estimate.model}
              {m.state === "done" && ` · last matched ${m.matched_at ? new Date(m.matched_at).toLocaleDateString(undefined, {day: "numeric", month: "short", year: "numeric"}) : ""}, ${Object.keys(board.topics).length} topics, ${usd(m.cost_usd)}`}
            </span>
          </>}
      {m.state === "failed" && <div className="bad small">The topic match failed: {m.error}</div>}
      {board.missing.length > 0 && <div className="warn small">{board.missing.length} paragraph(s) came back without topics; they show plain.</div>}
      {confirm && <div className="bar confirm">
        <span>This run is estimated at {usd(confirm.usd)}, above the {usd(confirm.line_usd)} line. Run it?</span>
        <button className="btn take" disabled={starting} onClick={() => match(true)}>Run it</button>
        <button className="btn" onClick={() => setConfirm(null)}>Cancel</button>
      </div>}
    </div>
    <div className="board-legend">
      <span><i className="sw g" />Green: subject also in another version</span>
      <span><i className="sw b" />Blue: subject only in this version</span>
      <span><i className="sw n" />Plain: not classified (tags, images, scraps)</span>
      <span>Tick a box when handled: runs of ticked paragraphs fold into one closed card; tap it to open. Copied text pastes plain, in the Doc's own style. Tap a topic to see it across versions.</span>
    </div>
    {topic && <div className="topic-bar"><span>Topic: {board.topics[topic] || topic}</span>
      <button className="btn" onClick={() => onRoute(boardId)}>Show all</button></div>}
    {error && <div className="status bad">{error}</div>}
    <div ref={cols} className="cols" style={{"--n": board.units.length} as React.CSSProperties}>
      {board.units.map(column)}
    </div>
    <div className="board-foot"><button className="btn" onClick={removeBoard}>Remove this board</button></div>
  </div>;
}
