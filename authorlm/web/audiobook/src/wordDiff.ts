// Word-level diff (LCS over words and the spaces between them): what the
// forms colour, removed struck in red, added in green. Plain TypeScript, no
// React, so tests/test_word_diff.py runs it under node.
//
// A section-sized form is ~900 words a side; a full LCS table over that is
// too large, and a diff that gave up on it showed the whole section deleted
// and re-added. So: the shared start and end are cut off first; what is left
// is diffed word by word when it is small enough, else paragraph by
// paragraph (matched paragraphs kept, each changed run diffed word by word).

export type Piece = [0 | 1 | -1, string];

const CAP = 400000;

function tokens(s: string): string[] {
  return s.split(/(\s+)/).filter(Boolean);
}

function push(out: Piece[], op: 0 | 1 | -1, s: string): void {
  if (!s) return;
  const last = out[out.length - 1];
  if (last && last[0] === op) last[1] += s; else out.push([op, s]);
}

// LCS over two sequences; `emit` gets each item with its op.
function lcs<T>(A: T[], B: T[], eq: (a: T, b: T) => boolean,
                emit: (op: 0 | 1 | -1, a: T | null, b: T | null) => void): void {
  const n = A.length, m = B.length;
  const L: number[][] = Array.from({ length: n + 1 }, () => new Array(m + 1).fill(0));
  for (let i = n - 1; i >= 0; i--) for (let j = m - 1; j >= 0; j--)
    L[i][j] = eq(A[i], B[j]) ? L[i + 1][j + 1] + 1 : Math.max(L[i + 1][j], L[i][j + 1]);
  let i = 0, j = 0;
  while (i < n && j < m) {
    if (eq(A[i], B[j])) { emit(0, A[i], B[j]); i++; j++; }
    else if (L[i + 1][j] >= L[i][j + 1]) { emit(-1, A[i], null); i++; }
    else { emit(1, null, B[j]); j++; }
  }
  while (i < n) emit(-1, A[i++], null);
  while (j < m) emit(1, null, B[j++]);
}

function wordsInto(out: Piece[], a: string, b: string): void {
  const A = tokens(a), B = tokens(b);
  let p = 0;
  while (p < A.length && p < B.length && A[p] === B[p]) p++;
  let s = 0;
  while (s < A.length - p && s < B.length - p
         && A[A.length - 1 - s] === B[B.length - 1 - s]) s++;
  push(out, 0, A.slice(0, p).join(""));
  const midA = A.slice(p, A.length - s), midB = B.slice(p, B.length - s);
  if (midA.length * midB.length <= CAP) {
    lcs(midA, midB, (x, y) => x === y, (op, x, y) => push(out, op, (op === 1 ? y : x) as string));
  } else if (!paragraphsInto(out, midA.join(""), midB.join(""))) {
    push(out, -1, midA.join(""));
    push(out, 1, midB.join(""));
  }
  push(out, 0, A.slice(A.length - s).join(""));
}

// Paragraph by paragraph; false when the text has too few paragraphs to
// make the split worth it (the caller then shows the run whole).
function paragraphsInto(out: Piece[], a: string, b: string): boolean {
  const PA = a.split(/(\n\s*\n)/), PB = b.split(/(\n\s*\n)/);
  if (PA.length < 3 && PB.length < 3) return false;
  if (PA.length * PB.length > CAP) return false;
  let runA = "", runB = "";
  const flush = () => {
    if (runA || runB) {
      if (tokens(runA).length * tokens(runB).length <= CAP) wordsInto(out, runA, runB);
      else { push(out, -1, runA); push(out, 1, runB); }
    }
    runA = ""; runB = "";
  };
  lcs(PA, PB, (x, y) => x === y, (op, x, y) => {
    if (op === 0) { flush(); push(out, 0, x as string); }
    else if (op < 0) runA += x as string;
    else runB += y as string;
  });
  flush();
  return true;
}

export function diffWords(a: string, b: string): Piece[] {
  const out: Piece[] = [];
  wordsInto(out, a, b);
  return out;
}
