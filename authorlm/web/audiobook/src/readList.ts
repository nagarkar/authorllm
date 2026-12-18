// The reading list (owner, 2026-12-17: "pick which chapters you want, and
// you just add them to a list. You can reorder them ... And then you can hit
// read, and you can basically go through each of them and read the whole
// thing from start to finish"). The Browse view plays one chapter; with a
// list, the end of a chapter on it carries on into the next one.
//
// What survives a reload, and where (owner's rule in ~/.claude/CLAUDE.md,
// "Web page state survives a reload", 2026-11-21):
// - the list and its order → localStorage `authorlm.readList.<ms>`, a JSON
//   array of chapter stems: a personal choice, too long for a link;
// - whether reading through is on → localStorage `authorlm.reading.<ms>`
//   ("1" or absent): a personal setting. The place itself (chapter, clip,
//   second) is already kept by listenPlace.ts, so a reload resumes inside
//   the list, a few paragraphs from where it was, never from the top.
// Kept free of React and of the DOM so tests/test_read_list.py runs it
// under node.

const listKey = (ms: string) => `authorlm.readList.${ms}`;
const onKey = (ms: string) => `authorlm.reading.${ms}`;

function recall(key: string): string {
  try { return localStorage.getItem(key) || ""; } catch { return ""; }
}
function remember(key: string, value: string): void {
  try { if (value) localStorage.setItem(key, value); else localStorage.removeItem(key); } catch { /* storage off */ }
}

// The saved list, without chapters the book no longer has (`known`, when
// given) and without repeats.
export function loadList(ms: string, known?: string[]): string[] {
  let v: unknown = null;
  try { v = JSON.parse(recall(listKey(ms)) || "null"); } catch { v = null; }
  if (!Array.isArray(v)) return [];
  const out: string[] = [];
  for (const s of v) if (typeof s === "string" && s && !out.includes(s) && (!known || known.includes(s))) out.push(s);
  return out;
}

export function saveList(ms: string, list: string[]): void {
  if (ms) remember(listKey(ms), list.length ? JSON.stringify(list) : "");
}

export function loadReading(ms: string): boolean { return recall(onKey(ms)) === "1"; }
export function saveReading(ms: string, on: boolean): void { if (ms) remember(onKey(ms), on ? "1" : ""); }

export function add(list: string[], stem: string): string[] {
  return !stem || list.includes(stem) ? list : [...list, stem];
}

export function remove(list: string[], stem: string): string[] {
  return list.filter(s => s !== stem);
}

// The list with the chapter at `i` moved one place up (-1) or down (1);
// unchanged at either end.
export function move(list: string[], i: number, dir: 1 | -1): string[] {
  const j = i + dir;
  if (i < 0 || i >= list.length || j < 0 || j >= list.length) return list;
  const out = list.slice();
  [out[i], out[j]] = [out[j], out[i]];
  return out;
}

// The chapter read after `stem`, or "" when `stem` is the last on the list
// or not on it.
export function after(list: string[], stem: string): string {
  const i = list.indexOf(stem);
  return i < 0 ? "" : list[i + 1] || "";
}
