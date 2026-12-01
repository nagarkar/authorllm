// The unit form edited in place, in the Doc's form notation (form_grammar.py):
// `<<old>>` is removed text, struck in red; `{{new}}` is added text, in green;
// a replacement is `<<old>>{{new}}`. Plain TypeScript, no React and no DOM, so
// tests/test_form_marks.py runs it under node, as test_word_diff.py runs
// wordDiff.ts.
//
// The editor's state is one string, the marked text; the page re-renders it
// after every keystroke, so what is on screen and what is saved can never
// drift apart. The editing rule (one line in the UI, EDIT_RULE):
// - what is typed outside a mark is added text: it goes into `{{…}}` (the
//   neighbouring addition when there is one), and text typed inside a struck
//   `<<…>>` lands just after it;
// - deleting plain text strikes it: it becomes a cut `<<…>>` (owner,
//   2026-12-01: "any sequence of consecutive characters deleted is
//   converted into a cut"). A cut it touches is extended, never doubled, so
//   a held Backspace grows one cut; Backspace or Delete beside a cut, or on
//   its brackets, steps over it and strikes the next letter; inside struck
//   text it only moves the caret;
// - a deletion with no plain text in it (select a cut, part of one, or a
//   whole `<<old>>{{new}}`, and delete) brings the struck words back as
//   plain text and drops the green ones: it undoes the change; a typed-over
//   selection strikes the plain text and adds the typing after it,
//   `<<old>>{{new}}`;
// - deleting green text drops it; Backspace on a `{{…}}`'s closing `}}`
//   deletes its last letter, so the brackets never go half.
// Saving keeps plain text and `{{…}}` contents and drops `<<…>>` contents
// (savedText). Markdown characters are text like any other, so `*`, `**`,
// `#` and `[^RT3]` round-trip exactly; renderHtml only styles them.

// Imports nothing at run time, so node runs it without a bundler; the
// caller hands in wordDiff's pieces.
import type { Piece } from "./wordDiff";

export const EDIT_RULE = "What you type is added. What you delete is struck, joining a cut beside it; select struck words and delete to bring them back. Deleting green text drops it.";

const MARKERS = ["<<", ">>", "{{", "}}"];

// True when a text already holds the reserved markers (a TeX set such as
// `{{a},{b}}`): the page then edits it in the plain box instead, since the
// notation could not tell the author's braces from a form.
export function hasReserved(s: string): boolean {
  return MARKERS.some(m => s.includes(m));
}

// The form's word diff (diffWords(before, after)) written in the notation.
export function toMarked(pieces: Piece[]): string {
  return pieces.map(([op, s]) => op === 0 ? s : op < 0 ? cutOf(s) : `{{${s}}}`).join("");
}

// Removed text in its brackets, with the separator where it would touch
// them (SEP).
function cutOf(s: string): string {
  return `<<${s.startsWith("<") ? SEP : ""}${s}${s.endsWith(">") ? SEP : ""}>>`;
}

export interface Seg {
  kind: "text" | "del" | "add";
  start: number; end: number;      // the whole segment, brackets included
  inner: [number, number];         // between the brackets (text: = start, end)
}

// The marked text as plain runs and forms. A `<<` or `{{` with no closer is
// plain text (shown as a stray bracket, dropped on save).
export function parseMarks(s: string): Seg[] {
  const out: Seg[] = [];
  let i = 0, text = 0;
  const flush = (to: number) => { if (to > text) out.push({ kind: "text", start: text, end: to, inner: [text, to] }); };
  while (i < s.length) {
    // In a run of `<`, the cut opens at its last two: `a<<<b>>` is the
    // text `a<` and the cut `b` (a cut that starts with `<` is written with
    // a separator first, see SEP).
    if (s.startsWith("<<<", i)) { i++; continue; }
    const open = s.startsWith("<<", i) ? "<<" : s.startsWith("{{", i) ? "{{" : "";
    if (open) {
      const close = open === "<<" ? ">>" : "}}";
      const j = s.indexOf(close, i + 2);
      const between = j < 0 ? "" : s.slice(i + 2, j);
      if (j >= 0 && !between.includes("<<") && (open === "<<" || !between.includes("{{"))) {
        flush(i);
        out.push({ kind: open === "<<" ? "del" : "add", start: i, end: j + 2, inner: [i + 2, j] });
        i = text = j + 2;
        continue;
      }
    }
    i++;
  }
  flush(s.length);
  return out;
}

// What Save sends: plain text and the additions, without the removed text
// or any stray bracket.
export function savedText(s: string): string {
  return parseMarks(s).map(g => g.kind === "del" ? ""
    : g.kind === "add" ? s.slice(g.inner[0], g.inner[1])
    : MARKERS.reduce((t, m) => t.split(m).join(""), s.slice(g.start, g.end))).join("");
}

export interface Edited { text: string; caret: number; }

const inMarker = (g: Seg, a: number, b: number) =>
  (a >= g.start && b <= g.inner[0]) || (a >= g.inner[1] && b <= g.end);

// ------------------------------------------------------------ cuts

// A cut whose text starts with `<` or ends with `>` would touch its own
// brackets (`<<<x>>`, `<<x>>>`) and read back wrong; the writer puts this
// invisible separator inside the brackets there. It is not a character of
// the text: struck text is never saved, and a cut brought back drops it.
export const SEP = "\u2060";

// The marked text as characters, each plain, struck or added (brackets and
// a cut's separators are not characters). `at[i]` is character i's place
// in the string.
type Kind = Seg["kind"];
interface Chars { ch: string[]; kind: Kind[]; at: number[]; }

function chars(s: string): Chars {
  const out: Chars = { ch: [], kind: [], at: [] };
  for (const g of parseMarks(s))
    for (let i = g.inner[0]; i < g.inner[1]; i++) {
      if (g.kind === "del" && s[i] === SEP) continue;
      out.ch.push(s[i]); out.kind.push(g.kind); out.at.push(i);
    }
  return out;
}

// Characters back to marked text, one bracket pair per run (so two cuts
// that now touch become one). The caret goes at character boundary `k`;
// where a run ends or begins there, it sits between the runs, outside both
// brackets.
function write(c: Chars, k: number): Edited {
  let text = "", caret = -1;
  // A cut's text ending in `>` gets the separator before its `>>`; one
  // starting with `<`, after its `<<`.
  const close = (kind: Kind | null) => kind === "del" ? (text.endsWith(">") ? SEP : "") + ">>" : kind === "add" ? "}}" : "";
  const open = (kind: Kind, first: string) => kind === "del" ? (first === "<" ? "<<" + SEP : "<<") : kind === "add" ? "{{" : "";
  let prev: Kind | null = null;
  for (let i = 0; i < c.ch.length; i++) {
    if (c.kind[i] !== prev) {
      text += close(prev);
      if (i === k) caret = text.length;
      text += open(c.kind[i], c.ch[i]);
      prev = c.kind[i];
    } else if (i === k) caret = text.length;
    text += c.ch[i];
  }
  text += close(prev);
  return { text, caret: caret < 0 ? text.length : caret };
}

// The first and last character index of a struck run around index i.
function runStart(c: Chars, i: number): number { while (i > 0 && c.kind[i - 1] === c.kind[i]) i--; return i; }
function runEnd(c: Chars, i: number): number { while (i + 1 < c.kind.length && c.kind[i + 1] === c.kind[i]) i++; return i + 1; }

// Strike character i (plain), the caret then before the whole cut it
// joins (Backspace) or after it (Delete).
function strikeOne(s: string, i: number, forward: boolean): Edited {
  const c = chars(s);
  c.kind[i] = "del";
  return write(c, forward ? runEnd(c, i) : runStart(c, i));
}

// The segment whose inner text holds string position p.
const innerAt = (s: string, p: number) => parseMarks(s).find(g => p >= g.inner[0] && p < g.inner[1]);

// Backspace with the caret at `c`, by the rule above.
export function backspace(s: string, c: number): Edited {
  if (c <= 0) return { text: s, caret: 0 };
  const g = parseMarks(s).find(x => x.kind !== "text" && inMarker(x, c - 1, c));
  if (g && g.kind === "del") return g.start > 0 ? backspace(s, g.start) : { text: s, caret: 0 };
  if (g) {                                    // a green {{…}}
    if (c > g.inner[1]) {                     // on the closing }}
      if (g.inner[1] - g.inner[0] <= 1) return { text: s.slice(0, g.start) + s.slice(g.end), caret: g.start };
      const at = g.inner[1] - 1;
      return { text: s.slice(0, at) + s.slice(at + 1), caret: at };
    }
    return backspace(s, g.start);             // on the opening {{: the letter before it
  }
  const h = innerAt(s, c - 1);
  if (!h || h.kind === "add") return { text: s.slice(0, c - 1) + s.slice(c), caret: c - 1 };
  if (h.kind === "del") return { text: s, caret: c - 1 };
  return strikeOne(s, chars(s).at.indexOf(c - 1), false);
}

// Forward Delete with the caret at `c`.
export function forwardDelete(s: string, c: number): Edited {
  if (c >= s.length) return { text: s, caret: c };
  const g = parseMarks(s).find(x => x.kind !== "text" && inMarker(x, c, c + 1));
  if (g && g.kind === "del") return g.end < s.length ? forwardDelete(s, g.end) : { text: s, caret: s.length };
  if (g) {                                    // a green {{…}}
    if (c < g.inner[0]) {                     // on the opening {{
      if (g.inner[1] - g.inner[0] <= 1) return { text: s.slice(0, g.start) + s.slice(g.end), caret: g.start };
      const at = g.inner[0];
      return { text: s.slice(0, at) + s.slice(at + 1), caret: c };
    }
    return forwardDelete(s, g.end);           // on the closing }}: the letter after it
  }
  const h = innerAt(s, c);
  if (!h || h.kind === "add") return { text: s.slice(0, c) + s.slice(c + 1), caret: c };
  if (h.kind === "del") return { text: s, caret: c + 1 };
  return strikeOne(s, chars(s).at.indexOf(c), true);
}

// Put typed text in at `c`: inside the addition it touches, after a struck
// span it falls in, else in a new `{{…}}`. Whitespace alone, or text that
// carries its own brackets, goes in as typed.
export function insertAt(s: string, c: number, t: string): Edited {
  if (!t) return { text: s, caret: c };
  const segs = parseMarks(s);
  const inDel = segs.find(g => g.kind === "del" && c > g.start && c < g.end);
  if (inDel) c = inDel.end;
  const add = segs.find(g => g.kind === "add" && c >= g.inner[0] && c <= g.inner[1])
    || segs.find(g => g.kind === "add" && (c === g.end || c === g.start));
  if (add) {
    const at = c === add.end ? add.inner[1] : c === add.start ? add.inner[0] : c;
    return { text: s.slice(0, at) + t + s.slice(at), caret: at + t.length };
  }
  if (!t.trim() || hasReserved(t)) return { text: s.slice(0, c) + t + s.slice(c), caret: c + t.length };
  return { text: `${s.slice(0, c)}{{${t}}}${s.slice(c)}`, caret: c + 2 + t.length };
}

// Delete [a, b) by the rule: plain text in it is struck (joining any cut
// it touches), green text in it goes, struck text in it stays struck; but a
// range with no plain text in it (a cut, part of one, or a whole
// `<<old>>{{new}}`), not typed over, brings the struck words back as plain
// text: it undoes the change. The caret is left before the cut, or after it when text
// is typed over the range (so the typing follows: `<<old>>{{new}}`).
// A range of brackets alone takes them away as before: a struck span's
// words come back, an addition's become plain.
export function deleteRange(s: string, a: number, b: number, typing = false): Edited {
  if (b <= a) return { text: s, caret: a };
  const c = chars(s);
  const hit: number[] = [];
  c.at.forEach((p, i) => { if (p >= a && p < b) hit.push(i); });
  if (!hit.length) return unmarkRange(s, a, b);
  const restore = !typing && hit.every(i => c.kind[i] !== "text");
  const drop = new Set<number>();
  for (const i of hit) {
    if (restore && c.kind[i] === "del") c.kind[i] = "text";
    else if (c.kind[i] === "text") c.kind[i] = "del";
    else if (c.kind[i] === "add") drop.add(i);
  }
  const first = hit[0], after = hit[hit.length - 1] + 1;
  const kept: Chars = { ch: [], kind: [], at: [] };
  let k = -1, firstKept = -1;
  for (let i = 0; i < c.ch.length; i++) {
    if (i === after) k = kept.ch.length;
    if (drop.has(i)) continue;
    if (i >= first && firstKept < 0) firstKept = kept.ch.length;
    kept.ch.push(c.ch[i]); kept.kind.push(c.kind[i]); kept.at.push(c.at[i]);
  }
  if (k < 0) k = kept.ch.length;
  if (firstKept < 0) firstKept = kept.ch.length;
  if (typing) return write(kept, firstKept < kept.ch.length && kept.kind[firstKept] === "del" && k > firstKept ? runEnd(kept, k - 1) : k);
  if (restore || firstKept >= kept.ch.length || kept.kind[firstKept] !== "del") return write(kept, firstKept);
  return write(kept, runStart(kept, firstKept));
}

// The old deletion of brackets with no letters between them.
function unmarkRange(s: string, a: number, b: number): Edited {
  const segs = parseMarks(s);
  const keep = new Array<boolean>(s.length).fill(true);
  for (let i = a; i < b; i++) keep[i] = false;
  for (const g of segs) {
    if (g.kind === "text") continue;
    const touched = a < g.end && b > g.start && (a < g.inner[0] || b > g.inner[1]);
    if (touched) {
      for (let i = g.inner[0]; i < g.inner[1]; i++) keep[i] = !(g.kind === "del" && s[i] === SEP);
      for (let i = g.start; i < g.inner[0]; i++) keep[i] = false;
      for (let i = g.inner[1]; i < g.end; i++) keep[i] = false;
    }
  }
  let text = "", caret = 0;
  for (let i = 0; i < s.length; i++) {
    if (keep[i]) text += s[i];
    if (i < b) caret = text.length;
  }
  return { text, caret };
}

// The browser changed `prev` into `next` (typing, a selection deleted or
// typed over, autocorrect): the same change made by the rule. Where the
// change is is found by the common start and end of the two texts; `caret`,
// where the browser left the caret in `next`, settles which of two equal
// letters was typed (" quickly" typed before " home" is not "quickly ").
export function applyEdit(prev: string, next: string, caret?: number): Edited {
  const qMax = caret === undefined ? Infinity : next.length - caret;
  let q = 0;
  while (q < qMax && q < prev.length && q < next.length
         && prev[prev.length - 1 - q] === next[next.length - 1 - q]) q++;
  let p = 0;
  while (p < prev.length - q && p < next.length - q && prev[p] === next[p]) p++;
  if (caret === undefined) {                  // no hint: longest common start first
    p = 0;
    while (p < prev.length && p < next.length && prev[p] === next[p]) p++;
    q = 0;
    while (q < prev.length - p && q < next.length - p
           && prev[prev.length - 1 - q] === next[next.length - 1 - q]) q++;
  }
  // A browser types a space at a line's end as a no-break space; typed, it
  // is a space (the essay's own no-break spaces are left alone).
  const a = p, b = prev.length - q, typed = next.slice(p, next.length - q).replace(/ /g, " ");
  if (!typed && b - a > 0 && b - a <= 2) {
    const g = parseMarks(prev).find(x => x.kind !== "text" && inMarker(x, a, b));
    if (g) return backspace(prev, b);
  }
  const cut = deleteRange(prev, a, b, !!typed);
  return insertAt(cut.text, cut.caret, typed);
}

// ------------------------------------------------------------ rendering

const esc = (t: string) => t.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
const mark = (cls: string, t: string) => `<span class="${cls}">${esc(t)}</span>`;

// Bold, italic and footnote markers inside one run; every character stays,
// the Markdown ones dimmed.
const INLINE = /(\*\*[^*\n]+?\*\*|\*[^*\n]+?\*|(?<![\w])_[^_\n]+?_(?![\w])|\[\^[^\]\s]+\]:?)/g;

function inline(t: string): string {
  let out = "", last = 0;
  for (const m of t.matchAll(INLINE)) {
    const w = m[0], at = m.index!;
    out += esc(t.slice(last, at));
    if (w.startsWith("[^")) out += mark("md-fn", w);
    else {
      const n = w.startsWith("**") ? 2 : 1;
      const tag = n === 2 ? "b" : "i";
      out += `<${tag}>${mark("md-mk", w.slice(0, n))}${esc(w.slice(n, -n))}${mark("md-mk", w.slice(-n))}</${tag}>`;
    }
    last = at + w.length;
  }
  return out + esc(t.slice(last));
}

// Each line's class: a heading (`# …`) or a footnote definition (`[^RT3]: …`).
function lineClasses(s: string): { start: number; end: number; cls: string; lead: number }[] {
  const out = [];
  let start = 0;
  for (const line of s.split("\n")) {
    const h = /^#{1,6} /.exec(line), f = /^\[\^[^\]\s]+\]:/.test(line);
    out.push({ start, end: start + line.length, cls: h ? "md-h" : f ? "md-fndef" : "", lead: h ? h[0].length : 0 });
    start += line.length + 1;
  }
  return out;
}

// One run of plain or form text, split at line ends so a heading's or a
// definition's style follows its line; a heading's `# ` is dimmed.
function run(s: string, from: number, to: number, lines: ReturnType<typeof lineClasses>): string {
  let out = "";
  for (const l of lines) {
    const a = Math.max(from, l.start), b = Math.min(to, l.end);
    if (a < b) {
      const lead = l.lead && a < l.start + l.lead ? Math.min(b, l.start + l.lead) : a;
      const body = (lead > a ? mark("md-mk", s.slice(a, lead)) : "") + inline(s.slice(lead, b));
      out += l.cls ? `<span class="${l.cls}">${body}</span>` : body;
    }
    if (l.end >= from && l.end < to) out += "\n";
  }
  return out;
}

// The marked text as HTML whose text is exactly `s`: forms in the page's
// diff colours with their brackets dimmed, Markdown styled with its
// characters dimmed. A trailing newline gets a <br data-end> so the browser
// shows the empty last line (the page's reader skips it).
export function renderHtml(s: string): string {
  const lines = lineClasses(s);
  let out = "";
  for (const g of parseMarks(s)) {
    if (g.kind === "text") {
      const raw = s.slice(g.start, g.end);
      out += hasReserved(raw)
        ? raw.split(/(<<|>>|\{\{|\}\})/).map(p => MARKERS.includes(p) ? mark("fm-stray", p) : esc(p)).join("")
        : run(s, g.start, g.end, lines);
      continue;
    }
    const [tag, cls] = g.kind === "del" ? ["del", "del"] : ["ins", "add"];
    out += `<${tag} class="${cls}">${mark("fm-br", s.slice(g.start, g.inner[0]))}`
      + run(s, g.inner[0], g.inner[1], lines) + `${mark("fm-br", s.slice(g.inner[1], g.end))}</${tag}>`;
  }
  return s.endsWith("\n") ? out + "<br data-end>" : out;
}
