// Mix, don't interrupt (author's ask 2026-11-21): on iPhone a page that
// plays audio normally pauses whatever else is playing (YouTube, music).
// Safari's Audio Session API (iOS 16.4+) lets the page say its sound is
// "ambient": it plays alongside other audio instead of stopping it. Note
// that ambient sound follows the ring/silent switch. Browsers without the
// API ignore this and behave as before.
//
// "ambient" is the page's type for the whole visit. The one exception is
// the workflow chime (`ping.ts`), which must sound past the silent switch
// (owner, 2026-12-11: "I haven't heard any chimes on this page so far"):
// only "playback" does that, and "playback" stops other apps' audio, so the
// page holds it for the chime alone and then goes back to "ambient". Held
// any longer, Listen would stop YouTube again.

type AudioSession = { type: string };

function session(): AudioSession | undefined {
  try { return (navigator as Navigator & { audioSession?: AudioSession }).audioSession; }
  catch { return undefined; }
}

export function mixWithOtherAudio() {
  const s = session();
  try { if (s) s.type = "ambient"; } catch { /* not settable here */ }
}

let restoreTo: string | null = null;
let restoreTimer: number | undefined;

/** A short sound about to start that must be heard past the silent switch:
 *  the page plays as "playback" for `ms`, then returns to the type it had
 *  before (a second call inside the window extends it). */
export function playbackFor(ms: number): void {
  const s = session();
  if (!s) return;
  try {
    if (restoreTo === null) restoreTo = s.type;
    s.type = "playback";
  } catch { restoreTo = null; return; }
  window.clearTimeout(restoreTimer);
  restoreTimer = window.setTimeout(() => {
    try { if (restoreTo !== null) s.type = restoreTo; } catch { /* not settable */ }
    restoreTo = null;
  }, ms);
}
