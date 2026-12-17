import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { seekWhenReady } from "./listenPlace";
import { recall, remember } from "./remember";
import { request } from "./transport";
import { useAudioEpoch } from "./audioGain";

// The Narration view (authorlm/narration.py): the paid ElevenLabs voices that
// read the book, and several chapters generated or joined at once.
//
// What survives a reload, and where (owner's rule 2026-11-21):
// - which of the two tabs is open → the URL hash, #<ms>/narration[:voices]:
//   it names what is being looked at (App.tsx writes it);
// - the ticked chapters → localStorage authorlm.narrationPick.<ms>: a choice
//   half made, and too long for a link;
// - which chapters the voices are counted over → localStorage
//   authorlm.narrationScope.<ms>: a personal setting;
// - what is in the player, and the second it was at → localStorage
//   authorlm.narrationPlay.<ms>: a position, put back paused;
// - how far down each tab was scrolled → localStorage
//   authorlm.narrationScroll.<ms>.<tab>: a position.
// The confirm sheet is not kept: it is a moment, and spending asks afresh.

export type NarrationTab = "chapters" | "voices";
export interface BatchJob { id: number; kind: string; stem: string; title: string; state: string; done: number; of: number; message: string; characters: number; charactersDone: number; }
export interface Batch { id: number; active: boolean; stopping: boolean; paragraphs: number; done: number; characters: number; charactersDone: number; jobs: BatchJob[]; }
interface Account { remaining: number; used: number; limit: number; at: string; }
interface VoiceShare { paragraphs: number; left: number; charactersLeft: number; }
interface ChapterRow {
  stem: string; title: string; depth: number; under: string[]; total: number; left: number; charactersLeft: number;
  voices: Record<string, VoiceShare>; joinedUrl: string | null; joinStale: boolean; durationSecs: number | null;
}
interface Book { manuscript: string; title: string; chapters: ChapterRow[]; account: Account | null; pendingCharacters: number; changed: boolean; jobs: { batch: Batch | null }; }
interface Setting { model: string; stability: number; similarity: number; speed: number; paragraphs: number; }
interface Voice {
  key: string; voiceName: string; voiceId: string; note: string; settings: Setting[]; state: "ok" | "gone" | "none" | "unknown"; detail: string;
  accountName: string; sampleUrl: string | null; fromBook: { stem: string; title: string; ordinal: number; url: string } | null;
}
interface Voices { voices: Voice[]; account: Account | null; preview: { current: string; missing: string[] }; }

const fmt = (n: number) => n.toLocaleString();
const some = (n: number, one: string) => `${fmt(n)} ${one}${n === 1 ? "" : "s"}`;
const mmss = (s: number) => `${Math.floor(s / 60)}:${String(Math.floor(s % 60)).padStart(2, "0")}`;
const role = (key: string) => key.replace(/_/g, " ");
const cannotRead = (v: Voice) => v.state === "gone" || v.state === "none";

function readJson<T>(key: string): T | null {
  try { return JSON.parse(recall(key) || "null") as T | null; } catch { return null; }
}

// The way in from Browse: two full-size doors, each saying what is inside.
export function NarrationDoors({ onOpen }: { onOpen: (tab: NarrationTab) => void }) {
  const [info, setInfo] = useState<Voices | null>(null);
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    let live = true;
    request<Voices>("narrationVoices", {}).then(v => { if (live) setInfo(v); }).catch(() => { if (live) setFailed(true); });
    return () => { live = false; };
  }, []);
  const bad = info?.voices.filter(cannotRead) ?? [];
  const names = [...new Set(info?.voices.map(v => v.voiceName || role(v.key)) ?? [])];
  return (
    <div className="nar-doors">
      <button className="nar-door" onClick={() => onOpen("voices")}>
        <b>🎙 Narration voices</b>
        <span className={bad.length ? "bad" : ""}>{bad.length ? `${bad.map(v => v.voiceName || role(v.key)).join(", ")}: not available`
          : info ? names.join(", ") : failed ? "Who reads each part, with samples" : "Checking the voices…"}</span>
      </button>
      <button className="nar-door" onClick={() => onOpen("chapters")}>
        <b>✦ Several chapters</b>
        <span>Choose chapters, generate, join{info?.account ? ` · ${fmt(info.account.remaining)} characters left` : ""}</span>
      </button>
    </div>
  );
}

// The batch on the queue, on this view and on Browse.
export function BatchProgress({ batch, onStop }: { batch: Batch; onStop: () => void }) {
  const run = batch.jobs.find(j => j.state === "running");
  const waiting = batch.jobs.filter(j => j.state === "queued").length;
  const count = (state: string) => batch.jobs.filter(j => j.state === state).length;
  const joins = batch.jobs.filter(j => j.kind === "stitch");
  const paid = batch.jobs.some(j => j.kind === "generate");
  const failed = batch.jobs.filter(j => j.state === "failed");
  const pct = paid ? (batch.paragraphs ? 100 * batch.done / batch.paragraphs : 0) : 100 * joins.filter(j => j.state === "done").length / joins.length;
  return (
    <div className="nar-batch" role="status">
      <div className="nar-batch-head">
        <b>{batch.active ? <><span className="spin" /> {batch.stopping ? "Stopping after this paragraph" : run ? `${run.kind === "stitch" ? "Joining" : "Generating"} ${run.title}` : "Starting"}</>
          : `${failed.length ? "Finished with a problem" : count("stopped") ? "Stopped" : "Finished"}: ${count("done")} of ${some(batch.jobs.length, "chapter")} done`}</b>
        {batch.active && <button className="btn retake" disabled={batch.stopping && !waiting} onClick={onStop}>■ Stop</button>}
      </div>
      <progress max={100} value={pct} aria-label="Progress of the chosen chapters" />
      <div className="small">
        {paid && <>{fmt(batch.done)} of {some(batch.paragraphs, "paragraph")} · {fmt(batch.charactersDone)} of {fmt(batch.characters)} characters</>}
        {joins.length > 0 && <>{paid ? " · " : ""}{joins.filter(j => j.state === "done").length} of {joins.length} joined</>}
        {waiting > 0 && <> · {some(waiting, "chapter")} waiting</>}
      </div>
      {batch.active && paid && <div className="small">Stop finishes the paragraph being read and starts no other. Every finished paragraph is kept and never paid for again.</div>}
      {failed.map(j => <div key={j.id} className="small bad">{j.title}: {j.message.replace(/^AudioError: /, "")}{j.kind === "generate" ? `. ${j.done} of ${j.of} finished and kept; generate the chapter again for the rest.` : ""}</div>)}
    </div>
  );
}

interface Playing { kind: "sample" | "book" | "joined"; id: string; }

export function Narration({ manuscript, tab, onTab, onChapter }: { manuscript: string; tab: NarrationTab; onTab: (t: NarrationTab) => void; onChapter: (stem: string) => void }) {
  const audioEpoch = useAudioEpoch();
  const [book, setBook] = useState<Book | null>(null);
  const [info, setInfo] = useState<Voices | null>(null);
  const [checking, setChecking] = useState(false);
  const [error, setError] = useState("");
  const [confirming, setConfirming] = useState(false);
  const [sending, setSending] = useState(false);
  const pickKey = `authorlm.narrationPick.${manuscript}`;
  const scopeKey = `authorlm.narrationScope.${manuscript}`;
  const playKey = `authorlm.narrationPlay.${manuscript}`;
  const [pick, setPick] = useState<string[]>(() => { const v = readJson<string[]>(pickKey); return Array.isArray(v) ? v : []; });
  const [scope, setScope] = useState<string>(() => recall(scopeKey));
  useEffect(() => remember(pickKey, pick.length ? JSON.stringify(pick) : ""), [pickKey, pick]);
  useEffect(() => remember(scopeKey, scope), [scopeKey, scope]);

  const load = useCallback(async () => {
    try { setBook(await request<Book>("narration", {})); }
    catch (err) { setError((err as Error).message); }
  }, []);
  const check = useCallback(async () => {
    setChecking(true);
    try { setInfo(await request<Voices>("narrationVoices", {})); }
    catch (err) { setError((err as Error).message); }
    setChecking(false);
  }, []);
  const batch = book?.jobs.batch ?? null;
  const active = !!batch?.active;
  useEffect(() => { void load(); const t = window.setInterval(load, active ? 2000 : 10000); return () => window.clearInterval(t); }, [load, active]);
  // The balance and the voices on opening, and again when a batch ends.
  useEffect(() => { if (!active) void check(); }, [check, active]);

  // ------------------------------------------------------------ the player
  const audioRef = useRef<HTMLAudioElement>(null);
  const [now, setNow] = useState<Playing | null>(null);
  const [paused, setPaused] = useState(true);
  const saved = useRef(0);
  const find = useCallback((p: Playing): { url: string; label: string } | null => {
    if (p.kind === "joined") {
      const c = book?.chapters.find(x => x.stem === p.id);
      return c?.joinedUrl ? { url: c.joinedUrl, label: c.title } : null;
    }
    const v = info?.voices.find(x => x.key === p.id);
    if (!v) return null;
    if (p.kind === "sample") return v.sampleUrl ? { url: v.sampleUrl, label: `${v.voiceName} · ElevenLabs sample` } : null;
    return v.fromBook ? { url: v.fromBook.url, label: `${v.voiceName} · ¶ ${v.fromBook.ordinal} of ${v.fromBook.title}` } : null;
  }, [book, info]);
  const keep = (force: boolean) => {
    const el = audioRef.current;
    if (!el || !now || (!force && Date.now() - saved.current < 2000)) return;
    saved.current = Date.now();
    remember(playKey, JSON.stringify({ ...now, t: Math.round(el.currentTime * 10) / 10 }));
  };
  const play = (p: Playing) => {
    const el = audioRef.current;
    const clip = find(p);
    if (!el || !clip) return;
    if (now && now.kind === p.kind && now.id === p.id && el.src) {
      if (el.paused) void el.play().catch(() => {}); else el.pause();
      return;
    }
    setError("");
    setNow(p);
    el.src = clip.url;
    seekWhenReady(el, 0);
    el.play().catch((err: unknown) => {
      if (err instanceof DOMException && err.name === "AbortError") return;
      setError(`Could not play ${clip.label}: ${(err as Error).message}`);
    });
  };
  const restored = useRef(false);
  useEffect(() => {
    const el = audioRef.current;
    if (restored.current || !book || !info || !el) return;
    restored.current = true;
    const was = readJson<Playing & { t: number }>(playKey);
    const clip = was && find(was);
    if (!was || !clip || now) return;
    setNow({ kind: was.kind, id: was.id });
    el.src = clip.url;
    seekWhenReady(el, was.t || 0);
  }, [book, info, find, now, playKey]);
  const sounding = (kind: Playing["kind"], id: string) => !!now && now.kind === kind && now.id === id && !paused;

  // ------------------------------------------------------------- the scroll
  const ready = tab === "chapters" ? !!book : !!book && !!info;
  const scrollKey = `authorlm.narrationScroll.${manuscript}.${tab}`;
  useEffect(() => {
    if (!ready) return;
    window.scrollTo({ top: parseInt(recall(scrollKey), 10) || 0 });
    let timer = 0;
    const on = () => { window.clearTimeout(timer); timer = window.setTimeout(() => remember(scrollKey, String(Math.round(window.scrollY))), 150); };
    window.addEventListener("scroll", on, { passive: true });
    return () => { window.removeEventListener("scroll", on); window.clearTimeout(timer); };
  }, [ready, scrollKey]);

  // ------------------------------------------------------------- the choice
  const inQueue = useMemo(() => new Set((batch?.jobs ?? []).filter(j => j.state === "queued" || j.state === "running").map(j => `${j.kind}:${j.stem}`)), [batch]);
  if (!book) return error ? <div className="status bad">{error}</div> : <div className="boot">Reading the chapters…</div>;
  const rows = book.chapters;
  const chosen = rows.filter(c => pick.includes(c.stem));
  const todo = chosen.filter(c => c.left > 0 && !inQueue.has(`generate:${c.stem}`));
  const joinable = chosen.filter(c => !c.left && (!c.joinedUrl || c.joinStale) && !inQueue.has(`stitch:${c.stem}`));
  const paragraphs = todo.reduce((n, c) => n + c.left, 0);
  const characters = todo.reduce((n, c) => n + c.charactersLeft, 0);
  const account = active ? book.account ?? info?.account ?? null : info?.account ?? book.account;
  const after = account ? account.remaining - book.pendingCharacters - characters : 0;
  const missing = (info?.voices ?? []).filter(v => cannotRead(v) && todo.some(c => (c.voices[v.key]?.left ?? 0) > 0));
  const blocked = !todo.length ? ""
    : book.changed ? "The manuscript just changed and is being exported again. The totals will be right in a few seconds."
    : missing.length ? `${missing.map(v => `${v.voiceName || role(v.key)} (${role(v.key)})`).join(", ")}: the ElevenLabs account cannot read in this voice. Leave out the chapters it reads, or give the role another voice in _audio/cast.md.`
    : !account ? (checking ? "Checking the characters left on ElevenLabs…" : "The characters left on the ElevenLabs account could not be read.")
    : after < 0 ? `${fmt(-after)} characters more than the account has left. Choose fewer chapters.` : "";
  const toggle = (stems: string[], on: boolean) => setPick(p => on ? [...new Set([...p, ...stems])] : p.filter(s => !stems.includes(s)));
  const all = rows.map(c => c.stem);
  const everyone = all.every(s => pick.includes(s));
  const send = async (method: string, params: Record<string, unknown>) => {
    setSending(true); setError("");
    try { await request(method, params); } catch (err) { setError((err as Error).message); }
    await load();
    setSending(false);
  };
  const overChosen = scope ? scope === "chosen" && chosen.length > 0 : chosen.length > 0;
  const counted = overChosen ? chosen : rows;
  const share = (key: string, over: ChapterRow[]) => over.reduce((a, c) => {
    const v = c.voices[key];
    return v ? { paragraphs: a.paragraphs + v.paragraphs, left: a.left + v.left, charactersLeft: a.charactersLeft + v.charactersLeft } : a;
  }, { paragraphs: 0, left: 0, charactersLeft: 0 });
  const clip = now && find(now);

  return (
    <div className="nar">
      <div className="nar-tabs" role="tablist" aria-label="Narration">
        <button role="tab" aria-selected={tab === "chapters"} className={`pill${tab === "chapters" ? " on" : ""}`} onClick={() => onTab("chapters")}>✦ Several chapters</button>
        <button role="tab" aria-selected={tab === "voices"} className={`pill${tab === "voices" ? " on" : ""}`} onClick={() => onTab("voices")}>🎙 Voices</button>
      </div>
      {error && <div className="status bad" role="alert">{error}</div>}
      {batch && <BatchProgress batch={batch} onStop={() => void send("stop", {})} />}

      {tab === "chapters" && <section className="card">
        <div className="nar-tools">
          <button className="pill" onClick={() => toggle(all, !everyone)}>{everyone ? "Select none" : "Select all"}</button>
          {pick.length > 0 && !everyone && <button className="pill" onClick={() => setPick([])}>Clear</button>}
          <span className="muted">{some(chosen.length, "chapter")} chosen</span>
        </div>
        {rows.map(c => {
          const on = pick.includes(c.stem);
          const part = [c.stem, ...c.under];
          const whole = part.every(s => pick.includes(s));
          const job = batch?.jobs.filter(j => j.stem === c.stem).pop();
          return (
            <div key={c.stem} className={`nar-row${on ? " on" : ""}${c.depth ? " nested" : ""}`}>
              <div className="nar-row-head"><label>
                <input type="checkbox" checked={on} onChange={e => toggle([c.stem], e.target.checked)} />
                <span className="nar-what">
                  <b>{c.title}</b>
                  <span className="small">{c.left ? <>{some(c.left, "paragraph")} left · {some(c.charactersLeft, "character")}{c.total > c.left ? ` · ${fmt(c.total - c.left)} of ${fmt(c.total)} recorded` : ""}</>
                    : <span className="ok">all {fmt(c.total)} recorded</span>}
                    {c.joinedUrl && <> · {c.joinStale ? <span className="warn">joined before later changes</span> : <span className="ok">joined</span>}{c.durationSecs ? ` ${mmss(c.durationSecs)}` : ""}</>}
                  </span>
                  {job && (batch?.active || job.state !== "done") && <span className={`small nar-job ${job.state}`}>
                    {job.state === "running" ? (job.kind === "stitch" ? "joining now" : `generating now: ${job.done} of ${job.of}`)
                      : job.state === "queued" ? (job.kind === "stitch" ? "waiting to be joined" : "waiting")
                      : job.state === "failed" ? "did not finish, see above" : job.state}
                  </span>}
                </span>
              </label>
              <button className="pill" aria-label={`Open ${c.title}`} onClick={() => onChapter(c.stem)}>Open</button></div>
              {(c.under.length > 0 || c.joinedUrl) && <div className="nar-row-actions">
                {c.under.length > 0 && <button className="pill" onClick={() => toggle(part, !whole)}>{whole ? "Clear this part" : `Whole part (${part.length})`}</button>}
                {c.joinedUrl && <button className={`pill${sounding("joined", c.stem) ? " on" : ""}`} aria-label={`Play ${c.title}, joined`} onClick={() => play({ kind: "joined", id: c.stem })}>{sounding("joined", c.stem) ? "❚❚ Pause" : "▶ Play"}</button>}
                {c.joinedUrl && <a className="pill" href={`${c.joinedUrl}&download=1`} download aria-label={`Download ${c.title}, joined`}>⤓ Download</a>}
              </div>}
            </div>
          );
        })}
      </section>}

      {tab === "voices" && <>
        <section className="card">
          <h2 className="nar-h">Paid narration: ElevenLabs</h2>
          <p className="muted">These voices make the audiobook. Every sample here is free. Only Generate and Retake use characters.</p>
          <div className="nar-tools">
            <label className="nar-scope"><span className="muted">Count paragraphs in</span>
              <select value={overChosen ? "chosen" : "book"} onChange={e => setScope(e.target.value)}>
                <option value="chosen" disabled={!chosen.length}>{chosen.length ? `the ${some(chosen.length, "chosen chapter")}` : "the chosen chapters (none yet)"}</option>
                <option value="book">the whole book</option>
              </select></label>
            <button className="pill" disabled={checking} onClick={() => void check()}>{checking ? "Checking…" : "Check again"}</button>
          </div>
          {account && <p className="small">{fmt(account.remaining)} of {fmt(account.limit)} characters left on the account</p>}
        </section>
        {!info && <div className="boot">{checking ? "Asking ElevenLabs about the voices…" : "The voices could not be read."}</div>}
        {info?.voices.map(v => {
          const n = share(v.key, counted);
          const [main, ...others] = v.settings;
          return (
            <article key={v.key} className={`card nar-voice${cannotRead(v) ? " lost" : ""}`}>
              <div className="nar-voice-head"><span className="nar-tag paid">PAID · ElevenLabs</span>
                {v.state === "ok" && <span className="small ok">available</span>}</div>
              <h3 className="display">{v.voiceName || "No voice chosen"} <span className="nar-role">reads {role(v.key)}</span></h3>
              {v.note && <p>{v.note}</p>}
              {v.state === "gone" && <p className="moved bad-note" role="alert">The ElevenLabs account can no longer reach this voice. Nothing can be generated in it until this role has another voice in _audio/cast.md.</p>}
              {v.state === "none" && <p className="moved bad-note" role="alert">This role has no ElevenLabs voice yet (_audio/cast.md), so its paragraphs cannot be generated.</p>}
              {v.state === "unknown" && <p className="moved">ElevenLabs could not be asked about this voice: {v.detail}</p>}
              {v.state === "ok" && v.detail && <p className="moved">{v.detail}</p>}
              <p className="nar-count">{n.paragraphs ? <><b>{some(n.paragraphs, "paragraph")}</b> {overChosen ? "in the chosen chapters" : "in the book"} · {n.left ? <b>{fmt(n.left)} left, {some(n.charactersLeft, "character")}</b> : "all recorded"}</>
                : `Reads nothing ${overChosen ? "in the chosen chapters" : "in the book"}`}</p>
              <p className="small">{main.model} · stability {main.stability} · similarity {main.similarity} · speed {main.speed}</p>
              {others.map((o, i) => <p key={i} className="small">In {some(o.paragraphs, "paragraph")} of the book: {o.model} · stability {o.stability} · similarity {o.similarity} · speed {o.speed}</p>)}
              <div className="actions seg">
                {v.sampleUrl && <button className={`btn preview${sounding("sample", v.key) ? " on" : ""}`} onClick={() => play({ kind: "sample", id: v.key })}>{sounding("sample", v.key) ? "❚❚ Pause" : "▶ Play sample"}</button>}
                {v.fromBook && <button className={`btn preview${sounding("book", v.key) ? " on" : ""}`} onClick={() => play({ kind: "book", id: v.key })}>{sounding("book", v.key) ? "❚❚ Pause" : "▶ From this book"}</button>}
              </div>
              {v.state === "ok" && !v.sampleUrl && <p className="small">ElevenLabs has no sample for this voice.</p>}
            </article>
          );
        })}
        {info && <section className="card nar-voice free">
          <div className="nar-voice-head"><span className="nar-tag">FREE · this Mac</span></div>
          <h3 className="display">{info.preview.current} <span className="nar-role">reads every Preview</span></h3>
          <p>The Mac's own voice, for checking the text. It costs nothing and is never in the finished audiobook. Change it with the 🔊 button in Browse.</p>
          {info.preview.missing.includes(info.preview.current) && <p className="moved">Not installed on this Mac.</p>}
        </section>}
      </>}

      <footer className={`player nar-foot${now || tab === "chapters" ? "" : " empty"}`}>
        <div className={`nar-player${now ? "" : " off"}`}>
          <div className="small">{clip?.label ?? ""}</div>
          <audio key={audioEpoch} ref={audioRef} controls preload="metadata" onPlay={() => setPaused(false)}
            onPause={() => { setPaused(true); keep(true); }} onTimeUpdate={() => keep(false)}
            onError={() => { if (now) setError(`${clip?.label ?? "The recording"} did not load. Try Play again.`); }} />
        </div>
        {tab === "chapters" && <div className="nar-act">
          <div className="nar-sum">
            {!chosen.length ? "Tick the chapters to generate or join."
              : todo.length ? <><b>{some(paragraphs, "paragraph")} · {some(characters, "character")}</b>{account && <> of {fmt(account.remaining)} left{book.pendingCharacters ? ` (${fmt(book.pendingCharacters)} already queued)` : ""}</>}</>
              : active && chosen.some(c => inQueue.has(`generate:${c.stem}`) || inQueue.has(`stitch:${c.stem}`)) ? "The chosen chapters are in the queue."
              : joinable.length ? `Every paragraph is recorded. ${some(joinable.length, "chapter")} ready to join.`
              : "The chosen chapters are generated and joined."}
          </div>
          {blocked && <div className="small bad" role="alert">{blocked}{!account && !checking && <> <button className="pill" onClick={() => void check()}>Check again</button></>}</div>}
          <div className="nar-buttons">
            <button className="btn gen" disabled={!todo.length || !!blocked || sending || !info} onClick={() => { setConfirming(true); void check(); }}>✦ Generate{todo.length ? ` ${some(todo.length, "chapter")}` : ""}</button>
            <button className="btn take" disabled={!joinable.length || sending} title="One file per chapter. Every paragraph needs its recording first."
              onClick={() => void send("joinChapters", { stems: joinable.map(c => c.stem) })}>Join{joinable.length ? ` ${some(joinable.length, "chapter")}` : ""}</button>
          </div>
        </div>}
      </footer>

      {confirming && todo.length > 0 && <div className="nar-confirm" onClick={e => { if (e.target === e.currentTarget) setConfirming(false); }}>
        <div className="overlay-box" role="dialog" aria-modal="true" aria-label="Confirm the paid generation">
          <div className="overlay-head"><span className="display">Generate {some(todo.length, "chapter")}?</span>
            <button className="close" onClick={() => setConfirming(false)} aria-label="Close without generating">✕</button></div>
          <div className="nar-confirm-body">
            <table><tbody>
              {todo.map(c => <tr key={c.stem}><td>{c.title}</td><td>{fmt(c.left)} ¶</td><td>{fmt(c.charactersLeft)}</td></tr>)}
              <tr className="total"><td>Characters to spend</td><td>{fmt(paragraphs)} ¶</td><td>{fmt(characters)}</td></tr>
              {account && <tr><td>Left on the account</td><td /><td>{fmt(account.remaining)}</td></tr>}
              {book.pendingCharacters > 0 && <tr><td>Already queued</td><td /><td>{fmt(book.pendingCharacters)}</td></tr>}
              {account && <tr><td>Left afterwards</td><td /><td>{fmt(after)}</td></tr>}
            </tbody></table>
            <p className="small"><b>Voices:</b> {(info?.voices ?? []).map(v => ({ v, n: share(v.key, todo) })).filter(x => x.n.left).map(x => `${x.v.voiceName || "none"} (${role(x.v.key)}) ${fmt(x.n.charactersLeft)}`).join(" · ")}</p>
            <p className="small">One chapter at a time, paragraphs that have a recording are left alone. You can stop at any paragraph and keep what is finished. If a chapter fails, the next one goes on.</p>
            {blocked && <p className="moved bad-note" role="alert">{blocked}</p>}
          </div>
          <div className="nar-buttons">
            <button className="btn gen" disabled={!!blocked || sending || checking} onClick={async () => {
              await send("generateChapters", { stems: todo.map(c => c.stem), characters });
              setConfirming(false);
              window.scrollTo({ top: 0 });
            }}>{checking ? "Checking…" : `Yes, spend ${fmt(characters)} characters`}</button>
            <button className="btn plain" onClick={() => setConfirming(false)}>No</button>
          </div>
        </div>
      </div>}
    </div>
  );
}
