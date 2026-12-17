// A dead sound chain (owner, 2026-12-17: "I can't hear anything on the
// authorLM page when I click preview ... The audio is running though, so
// it's playing, but it's not producing sound." and, after a reload fixed
// it: "When I was driving it did not"). Every <audio> the page plays goes
// through one Web Audio context (audioGain.tsx). iPhone Safari can suspend
// or interrupt that context (another app's sound, a navigation prompt, a car
// connecting) and not let the page start it again; the element then keeps
// "playing" with its time moving and no sound reaching the speaker, until a
// reload.
//
// While a routed element plays (its own time moving or not), the page
// samples the context's own clock once a second. A context that runs moves its clock; one that does
// not is asked to resume, and after `DEAD_AFTER` samples in a row without
// moving it is given up: the page builds a new context and new players.
export const SAMPLE_MS = 1000;
export const DEAD_AFTER = 3;

export type Verdict = "ok" | "resume" | "rebuild" | "wait";

export class ClockWatch {
  private lastAt = -Infinity;
  private lastClock = -1;
  private strikes = 0;

  /** One sample while a routed element plays: `now` in ms, `clock` the
   *  context's currentTime in seconds, `state` its state. */
  sample(now: number, clock: number, state: string): Verdict {
    if (now - this.lastAt < 0.8 * SAMPLE_MS) return "wait";
    // A gap since the last sample (a pause, a new clip) starts over.
    const fresh = now - this.lastAt > 3 * SAMPLE_MS;
    const moved = clock > this.lastClock + 0.2;
    this.lastAt = now;
    this.lastClock = clock;
    if (fresh || (state === "running" && moved)) { this.strikes = 0; return "ok"; }
    this.strikes += 1;
    if (this.strikes >= DEAD_AFTER) { this.strikes = 0; this.lastAt = -Infinity; return "rebuild"; }
    return "resume";
  }
}
