// The Browse view's listening place survives a reload (owner, 2026-12-01:
// "When I refresh, it doesn't pick up what it was doing ... I think we
// should track which clip and section I was listening to, where my cursor
// was (position in text), and scroll to that place"). Where each piece
// lives (owner's rule in ~/.claude/CLAUDE.md, "Web page state survives a
// reload", 2026-11-21):
// - the chapter and the clip (which paragraph, preview or take) → the URL
//   hash, `#<ms>/<stem>/<source>:<id>`: they name what is being listened
//   to and are worth a link (App.tsx writes the hash from `now`);
// - the playback time within that clip → localStorage
//   `authorlm.listenAt.<ms>.<stem>`, JSON {id, source, t, url}: a position,
//   personal, not worth a link (the url names the recording: a retake
//   starts from the top);
// - an open edit of a paragraph, its text and the cursor in it →
//   localStorage `authorlm.editDraft.<ms>.<stem>`, JSON {id, text, caret}
//   (caret is the character offset in the text): half-made text and a
//   position; Save or Cancel clears it;
// - the paragraph at the top of the view → localStorage
//   `authorlm.para.<ms>.<stem>` (ParaNav.tsx).

export type Source = "preview" | "take";
export interface Clip { source: Source; id: string; }

// "<stem>" or "<stem>/<source>:<id>" (the hash after "#<ms>/").
export function parseChapterHash(rest: string): { stem: string; clip: Clip | null } {
  const m = /^(.*)\/(preview|take):([0-9a-f]{32})$/.exec(rest);
  if (!m) return { stem: rest, clip: null };
  return { stem: m[1], clip: { source: m[2] as Source, id: m[3] } };
}

export function chapterHash(stem: string, clip: Clip | null): string {
  return clip ? `${stem}/${clip.source}:${clip.id}` : stem;
}

const timeKey = (ms: string, stem: string) => `authorlm.listenAt.${ms}.${stem}`;
const draftKey = (ms: string, stem: string) => `authorlm.editDraft.${ms}.${stem}`;

// Browser storage that never throws (as remember.ts; kept here so the
// module runs under node in tests/test_listen_place.py).
function recall(key: string): string {
  try { return localStorage.getItem(key) || ""; } catch { return ""; }
}
function remember(key: string, value: string): void {
  try { if (value) localStorage.setItem(key, value); else localStorage.removeItem(key); } catch { /* storage off */ }
}

function readJson<T>(key: string): T | null {
  try { return JSON.parse(recall(key) || "null") as T | null; } catch { return null; }
}

export function saveTime(ms: string, stem: string, clip: Clip, t: number, url = ""): void {
  if (!ms || !stem || !isFinite(t)) return;
  remember(timeKey(ms, stem), JSON.stringify({ id: clip.id, source: clip.source, t: Math.max(0, Math.round(t * 10) / 10), url }));
}

// The saved time for this clip, or 0 when the saved place is another clip
// or another recording of it.
export function loadTime(ms: string, stem: string, clip: Clip, url = ""): number {
  const v = readJson<{ id: string; source: string; t: number; url?: string }>(timeKey(ms, stem));
  if (v && url && v.url && v.url !== url) return 0;
  return v && v.id === clip.id && v.source === clip.source && typeof v.t === "number" && v.t > 0 ? v.t : 0;
}

export interface Draft { id: string; text: string; caret: number; }

export function saveDraft(ms: string, stem: string, d: Draft | null): void {
  if (!ms || !stem) return;
  remember(draftKey(ms, stem), d ? JSON.stringify(d) : "");
}

export function loadDraft(ms: string, stem: string): Draft | null {
  const v = readJson<Draft>(draftKey(ms, stem));
  return v && typeof v.id === "string" && typeof v.text === "string" ? { ...v, caret: Math.max(0, Math.min(v.text.length, v.caret | 0)) } : null;
}

// Seek to `t` once the element knows the clip's length (setting
// currentTime before then is ignored on iOS). Call it on every new src:
// a seek still waiting from the previous clip is dropped, so it can never
// land on the next one.
const pendingSeek = new WeakMap<HTMLMediaElement, () => void>();
export function seekWhenReady(el: HTMLMediaElement, t: number): void {
  const old = pendingSeek.get(el);
  if (old) { el.removeEventListener("loadedmetadata", old); pendingSeek.delete(el); }
  if (!(t > 0)) return;
  if (el.readyState >= 1) { el.currentTime = t; return; }
  const on = () => { el.removeEventListener("loadedmetadata", on); pendingSeek.delete(el); el.currentTime = t; };
  pendingSeek.set(el, on);
  el.addEventListener("loadedmetadata", on);
}

// The load watchdog (the freeze the owner saw, 2026-12-01: "occasionally
// freezes when I play an audio, showing the loading sign"). A clip that has
// not started playing `ms` after it was asked for, or that waits that long
// mid-play, or that fails, calls `onStuck` once, instead of leaving the
// player spinning. Paused by the listener is not stuck. Returns a cancel.
export function watchLoad(el: HTMLMediaElement, onStuck: (why: string) => void, ms = 25000): () => void {
  let timer = 0;
  let done = false;
  const stop = () => { window.clearTimeout(timer); timer = 0; };
  const fire = (why: string) => { if (done) return; done = true; stop(); off(); onStuck(why); };
  const arm = () => { stop(); timer = window.setTimeout(() => fire(`no sound after ${Math.round(ms / 1000)} s`), ms); };
  const onPlaying = () => stop();
  const onWaiting = () => { if (!el.paused) arm(); };
  const onPause = () => stop();
  const onError = () => fire(el.error?.message || "the clip could not be loaded");
  const events: [string, () => void][] = [["playing", onPlaying], ["waiting", onWaiting], ["stalled", onWaiting], ["pause", onPause], ["error", onError]];
  for (const [k, f] of events) el.addEventListener(k, f);
  const off = () => { for (const [k, f] of events) el.removeEventListener(k, f); };
  arm();
  return () => { done = true; stop(); off(); };
}

// The same url asked for again, past any cache of the stuck answer.
export function retryUrl(url: string, n: number): string {
  return `${url}${url.includes("?") ? "&" : "?"}retry=${n}`;
}
