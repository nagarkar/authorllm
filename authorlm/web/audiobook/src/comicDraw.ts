// Lettering geometry shared by the strip editor's SVG view and its canvas
// export, so what the author places is exactly what ships. Every box lives in
// a 1000 × 1000 panel space; the stored layout holds fractions of it
// (comic.py save_layout).

export const S = 1000;
export type Kind = "speech" | "thought" | "shout" | "whisper" | "caption" | "sfx";
// `tb` is where the tail leaves the balloon, as a fraction of its width
// (0.5, the middle, when unset), so a tail can start on either side.
// `j` is the second oval of a joined balloon (a line with ` // ` in it):
// one speaker, two beats, the ovals joined by a narrow neck.
export interface Area { x: number; y: number; w: number; h: number; }
export interface Box extends Area { n: number; tx?: number; ty?: number; tb?: number; rot?: number; j?: Area; }

/** A joined balloon's two halves, split at the first ` // `; null for a
 *  plain balloon. */
export function halves(text: string): [string, string] | null {
  const m = text.match(/\s*\/\/\s*/);
  if (!m || m.index == null) return null;
  const a = text.slice(0, m.index).trim(), b = text.slice(m.index + m[0].length).trim();
  return a && b ? [a, b] : null;
}

/** Where a joined balloon's second oval goes when the author has not placed
 *  it: below the first and a little to the side, inside the panel. */
export function secondOval(b: Area): Area {
  const w = b.w * 0.85, h = b.h * 0.85;
  const right = b.x + b.w / 2 < 0.5;
  const x = Math.max(0.02, Math.min(0.98 - w, b.x + (right ? b.w * 0.3 : -b.w * 0.15)));
  // A short gap leaves the neck visible between the two.
  return { x, y: Math.max(0.02, Math.min(0.98 - h, b.y + b.h + 0.04)), w, h };
}

/** The neck between the two ovals, in panel units: a band from one centre
 *  to the other, narrow against the smaller oval. */
export function neck(a: Area, b: Area): string {
  const ax = (a.x + a.w / 2) * S, ay = (a.y + a.h / 2) * S, bx = (b.x + b.w / 2) * S, by = (b.y + b.h / 2) * S;
  const len = Math.hypot(bx - ax, by - ay) || 1, half = Math.min(a.h, b.h, a.w, b.w) * S * 0.08;
  const nx = (-(by - ay) / len) * half, ny = ((bx - ax) / len) * half;
  return `M${ax + nx},${ay + ny}L${bx + nx},${by + ny}L${bx - nx},${by - ny}L${ax - nx},${ay - ny}Z`;
}

/** Where the tail leaves the balloon, in panel fractions. */
export function tailBase(b: Box): { x: number; y: number } {
  return { x: b.x + Math.max(0.1, Math.min(0.9, b.tb ?? 0.5)) * b.w, y: b.y + b.h / 2 };
}
export interface PanelLayout { balloons: Box[]; sfx: Box[]; }
export interface Line { n: number; kind: Kind; speaker: string; text: string; }

let measurer: CanvasRenderingContext2D | null = null;
function ctx(): CanvasRenderingContext2D {
  if (!measurer) measurer = document.createElement("canvas").getContext("2d")!;
  return measurer;
}

/** A stretch of a line lettered one way: `*italic*`, `**bold**`. */
export interface Run { t: string; b: boolean; i: boolean; }
export type Row = Run[];

/** The line's words as styled runs and hard rows. `*x*` is italic, `**x**`
 *  bold, `***x***` both; ` / ` breaks the balloon's line there (the script
 *  keeps one row per balloon, comic.py format_line). A mark with no partner
 *  stays as written, as comic.py plain() reads it. */
export function parse(text: string): Row[] {
  const parts = text.split(/(\*\*|\*)/);
  const keep: Record<string, number> = {};
  for (const m of ["**", "*"]) { const n = parts.filter(p => p === m).length; keep[m] = n - (n % 2); }
  const rows: Row[] = [[]]; let b = false, i = false;
  const push = (t: string) => {
    const row = rows[rows.length - 1], last = row[row.length - 1];
    if (last && last.b === b && last.i === i) last.t += t; else row.push({ t, b, i });
  };
  for (const p of parts) {
    if ((p === "**" || p === "*") && keep[p] > 0) { keep[p]--; if (p === "**") b = !b; else i = !i; continue; }
    p.split(/\s\/\s/).forEach((piece, k) => { if (k) rows.push([]); if (piece) push(piece); });
  }
  return rows.map(r => r.filter(x => x.t)).filter(r => r.length);
}

/** Every face the lettering may use, loaded before drawing, so an italic
 *  or bold word in an export is never set in a fallback font. */
export async function loadFaces(dialogue: string, sfx: string): Promise<void> {
  const faces = ["400", "700", "800", "italic 400", "italic 700", "italic 800"].map(f => `${f} 40px "${dialogue}"`);
  await Promise.all([...faces, `40px "${sfx}"`].map(f => document.fonts?.load(f).catch(() => [])));
}

export const rowText = (r: Row) => r.map(x => x.t).join("");

export function fontFor(kind: Kind, size: number, dialogue: string, sfx: string, run?: { b: boolean; i: boolean }): string {
  const it = run?.i ? "italic " : "";
  if (kind === "sfx") return `${it}${size}px "${sfx}", Impact, sans-serif`;
  // Dialogue is lettered bold already, so its bold is the heavier 800.
  const weight = kind === "caption" ? (run?.b ? 700 : 400) : (run?.b ? 800 : 700);
  return `${it}${weight} ${size}px "${dialogue}", "Comic Sans MS", sans-serif`;
}

/** How wide a row is when each run is set in its own font. */
export function rowWidth(r: Row, fontOf: (x: Run) => string): number {
  const c = ctx(); let w = 0;
  for (const x of r) { c.font = fontOf(x); w += c.measureText(x.t).width; }
  return w;
}

/** Wrap the line's rows to a width; a hard break always starts a new row. */
export function wrap(rows: Row[], width: number, fontOf: (x: Run) => string): Row[] {
  const out: Row[] = [];
  for (const hard of rows) {
    // Words, each a list of runs (a word can change style partway).
    const words: Row[] = [[]];
    for (const x of hard) x.t.split(/(\s+)/).forEach(piece => {
      if (/^\s+$/.test(piece)) words.push([]); else if (piece) words[words.length - 1].push({ ...x, t: piece });
    });
    let cur: Row = [];
    for (const word of words.filter(w => w.length)) {
      const next: Row = cur.length ? [...cur, { ...word[0], t: " " }, ...word] : word;
      if (!cur.length || rowWidth(next, fontOf) <= width) cur = next; else { out.push(cur); cur = word; }
    }
    if (cur.length) out.push(cur);
  }
  // Neighbouring words of one style become one run again.
  return out.map(r => r.reduce<Row>((acc, x) => {
    const last = acc[acc.length - 1];
    if (last && last.b === x.b && last.i === x.i) last.t += x.t; else acc.push({ ...x });
    return acc;
  }, []));
}

/** The lines and size that fit a box: the largest size up to the series'
 *  default whose wrapped lines fill at most the box's inner height. */
/** Each oval's words and the one size they share: a plain balloon has one
 *  part; a joined one, two, lettered at the same size. */
export function fitParts(line: Line, b: Box, dialogue: string, sfx: string, upper: boolean): { box: Area; lines: Row[]; size: number }[] {
  const two = line.kind !== "sfx" && b.j ? halves(line.text) : null;
  if (!two) return [{ box: b, ...fit(line, b, dialogue, sfx, upper) }];
  const boxes = [b, b.j!];
  const first = two.map((t, k) => fit({ ...line, text: t }, boxes[k], dialogue, sfx, upper));
  const size = Math.min(...first.map(f => f.size));
  return two.map((t, k) => ({ box: boxes[k], ...fit({ ...line, text: t }, boxes[k], dialogue, sfx, upper, size) }));
}

export function fit(line: Line, b: Area, dialogue: string, sfx: string, upper: boolean, most?: number): { lines: Row[]; size: number } {
  const up = line.kind === "sfx" || upper && line.kind !== "caption";
  const text = parse(line.text).map(r => r.map(x => ({ ...x, t: up ? x.t.toUpperCase() : x.t })));
  const w = b.w * S, h = b.h * S;
  const inner = line.kind === "caption" || line.kind === "sfx" ? 0.9 : 0.74;
  let size = Math.min(most ?? Infinity, line.kind === "sfx" ? Math.min(h * 0.8, 160) : 40);
  for (; size > 14; size -= 2) {
    const lines = wrap(text, w * inner, x => fontFor(line.kind, size, dialogue, sfx, x));
    if (lines.length * size * 1.12 <= h * (line.kind === "caption" ? 0.85 : 0.72)) return { lines, size };
  }
  return { lines: wrap(text, w * inner, x => fontFor(line.kind, 14, dialogue, sfx, x)), size: 14 };
}

/** The balloon outline as an SVG path in panel units (also fed to Path2D). */
export function outline(kind: Kind, b: Box): string {
  const x = b.x * S, y = b.y * S, w = b.w * S, h = b.h * S, cx = x + w / 2, cy = y + h / 2;
  if (kind === "caption") return `M${x},${y}h${w}v${h}h${-w}Z`;
  if (kind === "shout") {
    const pts: string[] = []; const spikes = 18;
    for (let i = 0; i < spikes * 2; i++) {
      const a = (i / (spikes * 2)) * Math.PI * 2, r = i % 2 ? 1 : 1.13;
      pts.push(`${cx + Math.cos(a) * w / 2 * r},${cy + Math.sin(a) * h / 2 * r}`);
    }
    return `M${pts.join("L")}Z`;
  }
  if (kind === "thought") {
    const bumps = 12; let d = "";
    for (let i = 0; i <= bumps; i++) {
      const a = (i / bumps) * Math.PI * 2;
      const px = cx + Math.cos(a) * w / 2, py = cy + Math.sin(a) * h / 2;
      d += i === 0 ? `M${px},${py}` : `A${w / 7},${h / 7} 0 0 1 ${px},${py}`;
    }
    return d + "Z";
  }
  const rx = w / 2, ry = h / 2;
  return `M${cx - rx},${cy}A${rx},${ry} 0 1 1 ${cx + rx},${cy}A${rx},${ry} 0 1 1 ${cx - rx},${cy}Z`;
}

/** The tail: a wedge from the balloon's middle to the tip, or for a thought
 *  two small bubbles on the way. Empty when there is no tip. */
export function tail(kind: Kind, b: Box): { wedge?: string; dots?: { x: number; y: number; r: number }[] } {
  if (b.tx == null || b.ty == null || kind === "caption" || kind === "sfx") return {};
  const base = tailBase(b);
  const cx = base.x * S, cy = base.y * S, tx = b.tx * S, ty = b.ty * S;
  if (kind === "thought") {
    return { dots: [0.55, 0.78].map((t, i) => ({ x: cx + (tx - cx) * (0.5 + t / 2), y: cy + (ty - cy) * (0.5 + t / 2), r: 16 - i * 6 })) };
  }
  const ang = Math.atan2(ty - cy, tx - cx), spread = Math.min(b.w, b.h) * S * 0.16;
  const px = Math.cos(ang + Math.PI / 2) * spread, py = Math.sin(ang + Math.PI / 2) * spread;
  return { wedge: `M${cx + px},${cy + py}L${tx},${ty}L${cx - px},${cy - py}Z` };
}

/** Where a speaker stands in a panel, as fractions of the picture: the
 *  middle of the figure (`x`), the top of the head, and the mouth. */
export interface Spot { x: number; head: number; mx: number; my: number; }

/** The cast id a speaker name stands for (comic.py speaker_cast): the
 *  series' `[names]`, else the name lowercased with spaces as hyphens. */
export function speakerId(speaker: string, names: Record<string, string> = {}): string {
  const key = speaker.trim().toLowerCase();
  const byLower = Object.fromEntries(Object.entries(names).map(([k, v]) => [k.toLowerCase(), v]));
  return String(byLower[key] || key.replace(/ /g, "-"));
}

/** Where the figures stand before anyone has looked at the art: the cast
 *  list runs left to right (the draft writes it so, and the render is told
 *  so: comic_page.staging), spread evenly, heads about a third down. */
export function stagingSpots(cast: string[]): Record<string, Spot> {
  const out: Record<string, Spot> = {};
  cast.forEach((c, i) => { const x = (i + 0.5) / cast.length; out[c] = { x, head: 0.3, mx: x, my: 0.4 }; });
  return out;
}

/** Spots from a look at the finished art (comic_page.fit_art). */
export function figureSpots(figures: { name: string; head_x: number; head_y: number; mouth_x: number; mouth_y: number }[]): Record<string, Spot> {
  return Object.fromEntries(figures.map(f => [f.name, { x: f.head_x, head: f.head_y, mx: f.mouth_x, my: f.mouth_y }]));
}

const clamp = (v: number, lo: number, hi: number) => Math.max(lo, Math.min(hi, v));

/** Where a line goes when the author has not placed it: captions across the
 *  top, sound effects low on the right, and balloons stacked down in
 *  reading order. A balloon whose speaker has a spot sits over that
 *  speaker, its tail leaving from the side nearest them and ending just
 *  short of the mouth; one without a spot takes alternate sides with its
 *  tail toward the lower middle. */
export function autoPlace(lines: Line[], spots: Record<string, Spot> = {}, names: Record<string, string> = {}): PanelLayout {
  const balloons: Box[] = [], sfx: Box[] = [];
  let y = 0.03, side = 0;
  for (const ln of lines) {
    if (ln.kind === "sfx") { sfx.push({ n: ln.n, x: 0.56, y: 0.62, w: 0.36, h: 0.18, rot: -8 }); continue; }
    if (ln.kind === "caption") { balloons.push({ n: ln.n, x: 0.02, y: 0.02, w: 0.96, h: 0.1 }); y = Math.max(y, 0.14); continue; }
    const words = ln.text.split(/\s+/).length;
    const h = Math.min(0.3, 0.1 + words * 0.012);
    const spot = spots[speakerId(ln.speaker, names)];
    if (spot) {
      const w = clamp(0.24 + words * 0.012, 0.32, 0.5);
      const x = clamp(spot.x - w / 2, 0.02, 0.98 - w);
      const ty = Math.max(y + h + 0.03, spot.my - 0.05);
      balloons.push({ n: ln.n, x, y, w, h, tx: spot.mx, ty, tb: clamp((spot.mx - x) / w, 0.1, 0.9) });
    } else {
      const w = 0.46, x = side % 2 ? 0.51 : 0.03;
      balloons.push({ n: ln.n, x, y, w, h, tx: x + w / 2 + (side % 2 ? 0.05 : -0.05), ty: Math.min(0.62, y + h + 0.14) });
    }
    y += h * 0.82; side++;
  }
  return { balloons, sfx };
}

/** The panel's boxes: the stored ones for lines that still exist, auto-placed
 *  ones (by `spots`, when given) for the rest. */
export function boxesFor(stored: PanelLayout | undefined, lines: Line[], spots: Record<string, Spot> = {}, names: Record<string, string> = {}): PanelLayout {
  const auto = autoPlace(lines, spots, names);
  const pick = (list: Box[] | undefined, n: number) => list?.find(b => b.n === n);
  return {
    balloons: lines.filter(l => l.kind !== "sfx").map(l => {
      const b = pick(stored?.balloons, l.n) || pick(auto.balloons, l.n)!;
      // A line with ` // ` gets its second oval; a line without one loses it.
      if (halves(l.text) && l.kind !== "caption") return b.j ? b : { ...b, j: secondOval(b) };
      if (!b.j) return b;
      const { j: _gone, ...rest } = b; return rest;
    }),
    sfx: lines.filter(l => l.kind === "sfx").map(l => pick(stored?.sfx, l.n) || pick(auto.sfx, l.n)!),
  };
}

/** One row centred on (cx, y), each run in its own font, as the SVG's
 *  nested tspans set it. */
function drawRow(c: CanvasRenderingContext2D, r: Row, cx: number, y: number, fontOf: (x: Run) => string, stroke: boolean) {
  let x = cx - rowWidth(r, fontOf) / 2; c.textAlign = "left";
  for (const run of r) {
    c.font = fontOf(run);
    if (stroke) c.strokeText(run.t, x, y);
    c.fillText(run.t, x, y); x += c.measureText(run.t).width;
  }
}

export interface Lettering { dialogue: string; sfx: string; upper: boolean; }

/** Draw a panel's art and lettering on a canvas of side `px`. */
export function drawPanel(c: CanvasRenderingContext2D, img: HTMLImageElement | null, lines: Line[], layout: PanelLayout, px: number, L: Lettering) {
  c.save();
  c.fillStyle = "#fff"; c.fillRect(0, 0, px, px);
  if (img) {
    const s = Math.max(px / img.naturalWidth, px / img.naturalHeight);
    const w = img.naturalWidth * s, h = img.naturalHeight * s;
    c.drawImage(img, (px - w) / 2, (px - h) / 2, w, h);
  }
  c.scale(px / S, px / S);
  const byN = new Map(lines.map(l => [l.n, l]));
  for (const b of layout.balloons) {
    const ln = byN.get(b.n); if (!ln) continue;
    const t = tail(ln.kind, b);
    c.lineWidth = 5; c.strokeStyle = "#000"; c.fillStyle = "#fff";
    c.setLineDash(ln.kind === "whisper" ? [14, 10] : []);
    if (t.wedge) { const p = new Path2D(t.wedge); c.fill(p); c.stroke(p); }
    if (t.dots) for (const d of t.dots) { c.beginPath(); c.arc(d.x, d.y, d.r, 0, Math.PI * 2); c.fill(); c.stroke(); }
    const nk = b.j ? new Path2D(neck(b, b.j)) : null;
    if (nk) { c.fill(nk); c.stroke(nk); }
    for (const a of b.j ? [b, b.j] : [b]) { const o = new Path2D(outline(ln.kind, { ...a, n: b.n })); c.fill(o); c.stroke(o); }
    c.setLineDash([]);
    // Fill the wedge and the neck once more so the ovals' outlines do not
    // cross the tail's mouth or the neck.
    if (t.wedge) c.fill(new Path2D(t.wedge));
    if (nk) c.fill(nk);
    c.fillStyle = "#000"; c.textBaseline = "middle";
    for (const part of fitParts(ln, b, L.dialogue, L.sfx, L.upper)) {
      const { lines: rows, size, box } = part;
      const cx = (box.x + box.w / 2) * S, cy = (box.y + box.h / 2) * S, lh = size * 1.12;
      rows.forEach((r, i) => drawRow(c, r, cx, cy + (i - (rows.length - 1) / 2) * lh, x => fontFor(ln.kind, size, L.dialogue, L.sfx, x), false));
    }
  }
  for (const b of layout.sfx) {
    const ln = byN.get(b.n); if (!ln) continue;
    const { lines: rows, size } = fit(ln, b, L.dialogue, L.sfx, true);
    c.save();
    c.translate((b.x + b.w / 2) * S, (b.y + b.h / 2) * S); c.rotate(((b.rot || 0) * Math.PI) / 180);
    c.textBaseline = "middle";
    c.lineJoin = "round"; c.lineWidth = size * 0.16; c.strokeStyle = "#fff"; c.fillStyle = "#000";
    rows.forEach((r, i) => drawRow(c, r, 0, (i - (rows.length - 1) / 2) * size, x => fontFor("sfx", size, L.dialogue, L.sfx, x), true));
    c.restore();
  }
  c.restore();
}

/** A line's words as a reader says them: no lettering marks, breaks or
 *  joins (comic.py plain() reads them the same way). */
export function plainWords(text: string): string {
  return parse(text.replace(/\s*\/\/\s*/g, " ")).map(rowText).join(" ").replace(/\s+/g, " ").trim();
}

const VOICE: Partial<Record<Kind, string>> = { thought: " (thinks)", shout: " (shouts)", whisper: " (whispers)" };

/** The strip as a script to paste anywhere: title, cast, then each panel a
 *  reader sees (hidden ones are left out, the rest numbered as shown), with
 *  every line after its speaker's name. */
export function scriptText(title: string, panels: { hidden: boolean; cast: string[]; lines: Line[] }[]): string {
  const shown = panels.filter(p => !p.hidden);
  const cast: string[] = [];
  for (const p of shown) for (const c of p.cast) if (!cast.includes(c.toLowerCase())) cast.push(c.toLowerCase());
  const name = (c: string) => c.replace(/\b\w/g, m => m.toUpperCase());
  const out = [title, "", `Cast: ${cast.map(name).join(", ")}`];
  shown.forEach((p, i) => {
    out.push("", `— Panel ${i + 1} —`);
    for (const l of p.lines) {
      const who = l.kind === "caption" ? "CAPTION" : l.kind === "sfx" ? "SOUND" : `${l.speaker.toUpperCase()}${VOICE[l.kind] ?? ""}`;
      out.push(`${who}: ${plainWords(l.text)}`);
    }
  });
  return out.join("\n") + "\n";
}
