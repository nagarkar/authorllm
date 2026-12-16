// A ping when a workflow model turn ends (owner, 2026-12-11: "During
// construction, I often have to wait while the next paragraph is being
// processed. Is there a way we can do a notification so I get a little ping
// or something like that so I know to go back to the tab and continue?").
//
// Three signals, each as far as the browser allows:
// - a short chime (Web Audio; a browser plays it only after the page has had
//   a tap or click, so the first pointerdown unlocks it);
// - the tab's title gains "● " until the page is looked at again;
// - a system notification, when chosen and the browser grants it (on an
//   iPhone only for the page added to the Home Screen), shown only while the
//   page is not in front.
// Which signals is a personal setting, kept in browser storage
// (`authorlm.wf.ping`: "off" | "sound" | "notify"; default "sound").

import { recall, remember } from "./remember";
import { playbackFor } from "./audioMix";

export type PingMode = "off" | "sound" | "notify";
export const PING_KEY = "authorlm.wf.ping";

export function pingMode(): PingMode {
  const m = recall(PING_KEY);
  return m === "off" || m === "notify" ? m : "sound";
}

export function setPingMode(m: PingMode): void {
  remember(PING_KEY, m === "sound" ? "" : m);
  if (m === "notify" && typeof Notification !== "undefined" && Notification.permission === "default")
    void Notification.requestPermission();
}

// On an iPhone, Web Audio plays in the "ambient" category, which the
// ring/silent switch mutes (owner, 2026-12-11: "I haven't heard any chimes
// on this page so far"). Safari 16.4+ lets a page play as "playback"
// instead, which the switch does not mute; but "playback" also stops other
// apps' audio, so it is held for the chime alone (`playbackFor`), never set
// on the first tap: that left the whole page in "playback" and Listen
// stopped YouTube. Nothing can sound while the phone is locked or Safari is
// in the background: iOS pauses the page.
const CHIME_MS = 1000;   // the two notes end by 0.5 s

let ctx: AudioContext | null = null;
function audio(): AudioContext | null {
  try {
    const AC = window.AudioContext || (window as unknown as { webkitAudioContext?: typeof AudioContext }).webkitAudioContext;
    if (!AC) return null;
    ctx = ctx || new AC();
    return ctx;
  } catch { return null; }
}
// The first tap or click unlocks sound for the rest of the visit.
if (typeof window !== "undefined")
  window.addEventListener("pointerdown", () => { void audio()?.resume(); }, { once: true, capture: true });

function chime(ok: boolean): void {
  const a = audio();
  if (!a) return;
  playbackFor(CHIME_MS);
  void a.resume();
  const notes = ok ? [660, 880] : [440, 330];
  notes.forEach((f, i) => {
    const o = a.createOscillator(), g = a.createGain();
    o.type = "sine"; o.frequency.value = f;
    const t = a.currentTime + i * 0.16;
    g.gain.setValueAtTime(0.0001, t);
    g.gain.exponentialRampToValueAtTime(0.25, t + 0.02);
    g.gain.exponentialRampToValueAtTime(0.0001, t + 0.3);
    o.connect(g).connect(a.destination);
    o.start(t); o.stop(t + 0.32);
  });
}

const MARK = "● ";
function markTitle(): void {
  if (!document.title.startsWith(MARK)) document.title = MARK + document.title;
  const clear = () => {
    if (document.visibilityState !== "visible") return;
    document.title = document.title.replace(MARK, "");
    document.removeEventListener("visibilitychange", clear);
    window.removeEventListener("focus", clear);
  };
  document.addEventListener("visibilitychange", clear);
  window.addEventListener("focus", clear);
  // Already in front: the mark goes after a moment.
  if (document.visibilityState === "visible" && document.hasFocus()) window.setTimeout(clear, 4000);
}

/** The menu's Test: the chime now, whatever the setting, from a tap (so
 *  the browser lets it sound). */
export function testPing(): void {
  void audio()?.resume().then(() => chime(true));
  try { navigator.vibrate?.(120); } catch { /* none */ }
}

/** The turn ended: `ok` when it brought its reply, false when it failed. */
export function ping(ok: boolean, what: string): void {
  const mode = pingMode();
  if (mode === "off") return;
  chime(ok);
  markTitle();
  try { navigator.vibrate?.(ok ? 120 : [80, 60, 80]); } catch { /* none */ }
  if (mode === "notify" && typeof Notification !== "undefined" && Notification.permission === "granted"
      && document.visibilityState !== "visible") {
    try { new Notification(ok ? "Ready for you" : "The turn stopped", { body: what, tag: "authorlm-workflow" }); }
    catch { /* a browser that only notifies from a service worker */ }
  }
}
