// Comments on a paragraph card, answered by an agent (owner, 2026-12-15:
// "In any paragraph, I'd like to add a comment or a question and have the
// agent respond to it"). The page side of authorlm/para_comments.py. Where
// each piece lives (owner's rule in ~/.claude/CLAUDE.md, "Web page state
// survives a reload", 2026-11-21):
// - the threads (his comments, the agent's answers, what was applied) →
//   the server's database (table paragraph_comments): they survive a
//   reload and a server restart, and the phone and the Mac see the same;
// - the open comment box, which paragraph or thread it is on, and the
//   half-typed text in it → localStorage `authorlm.commentDraft.<ms>.<stem>`,
//   JSON {id, thread, text}: half-made text, personal, not worth a link;
//   Send or Cancel clears it;
// - nothing in the URL: the chapter is already there, and a thread is found
//   under its paragraph.
// No React in this file, so tests/test_para_comments_page.py runs it under node.

// Mirrors para_comments._item.
export interface CommentItem {
  id: string; comment: string; state: "running" | "done" | "failed";
  at: string; finishedAt: string | null; elapsed: number;
  progress: { requests?: number; last?: string };
  error: string; interrupted: boolean;
  outcome: "" | "answer" | "form" | "inline" | "chat"; answer: string;
  proposed: string; was: string; reason: string;
  formStaged: boolean; formLink: string; formFile: string; formWhy: string;
  canApply: boolean; applied: { old: string; new: string } | null;
  generatedNote: string; chatPrompt: string; engine: string; model: string;
}
// Mirrors para_comments.threads.
export interface Thread {
  id: string; sectionId: string | null; found: "id" | "text" | "place" | "earlier";
  paragraphText: string; items: CommentItem[];
}
export interface Comments {
  stem: string; threads: Thread[]; running: number;
  engine: { name: string; billed: boolean };
  generated: string; referenceProblems: string[];
}
export interface Estimate { engine: string; model: string; input: number; output: number; dollars: number | null; why: string; }
export type PostReply = { id: string; thread: string } | { needsConfirm: true; estimate: Estimate };

// The open comment box: on paragraph `id`, adding to `thread` ("" for a new one).
export interface CommentDraft { id: string; thread: string; text: string; }

const draftKey = (ms: string, stem: string) => `authorlm.commentDraft.${ms}.${stem}`;

// Browser storage that never throws (as remember.ts; kept here so the
// module runs under node).
function recall(key: string): string {
  try { return localStorage.getItem(key) || ""; } catch { return ""; }
}
function remember(key: string, value: string): void {
  try { if (value) localStorage.setItem(key, value); else localStorage.removeItem(key); } catch { /* storage off */ }
}

export function saveCommentDraft(ms: string, stem: string, d: CommentDraft | null): void {
  if (!ms || !stem) return;
  remember(draftKey(ms, stem), d ? JSON.stringify({ id: d.id, thread: d.thread || "", text: d.text }) : "");
}

export function loadCommentDraft(ms: string, stem: string): CommentDraft | null {
  if (!ms || !stem) return null;
  try {
    const v = JSON.parse(recall(draftKey(ms, stem)) || "null") as Partial<CommentDraft> | null;
    if (!v || typeof v.id !== "string" || typeof v.text !== "string") return null;
    return { id: v.id, thread: typeof v.thread === "string" ? v.thread : "", text: v.text };
  } catch { return null; }
}

// The chapter's threads by the paragraph each is on now; `earlier` holds
// those whose paragraph is no longer in the chapter as it was commented on
// (shown at the top of the chapter, on the earlier wording). A thread whose
// paragraph the page does not have yet (the export is a poll behind) waits
// with the earlier ones rather than vanish.
export function groupThreads(threads: Thread[], sectionIds: string[]): { bySection: Record<string, Thread[]>; earlier: Thread[] } {
  const have = new Set(sectionIds);
  const bySection: Record<string, Thread[]> = {};
  const earlier: Thread[] = [];
  for (const t of threads) {
    if (t.sectionId && have.has(t.sectionId)) (bySection[t.sectionId] ||= []).push(t);
    else earlier.push(t);
  }
  return { bySection, earlier };
}

// A draft opened on a paragraph that an edit has since given a new id
// follows its thread to the paragraph the thread is on now.
export function draftTarget(d: CommentDraft | null, threads: Thread[], sectionIds: string[]): string | null {
  if (!d) return null;
  if (sectionIds.includes(d.id)) return d.id;
  const t = d.thread ? threads.find(x => x.id === d.thread) : null;
  return t && t.sectionId && sectionIds.includes(t.sectionId) ? t.sectionId : null;
}

// How often to ask for the threads: quickly while an answer is on its way.
export const pollMs = (running: number): number => running > 0 ? 2000 : 20000;

// The ids of the answers that arrived between two reads (running before,
// not running now), so the page can refresh the chapter after an edit.
export function settled(before: Comments | null, after: Comments): CommentItem[] {
  if (!before) return [];
  const was = new Set(before.threads.flatMap(t => t.items).filter(i => i.state === "running").map(i => i.id));
  return after.threads.flatMap(t => t.items).filter(i => was.has(i.id) && i.state !== "running");
}

// "#<manuscript>/forms:<file>" → the file whose tab the Merge forms page opens on.
export function formsFile(link: string): string {
  const h = decodeURIComponent((link || "").replace(/^#/, ""));
  const at = h.indexOf("/forms:");
  return at >= 0 ? h.slice(at + 7) : "";
}

export function waitingLine(i: CommentItem): string {
  const reads = i.progress.requests ? ` · ${i.progress.requests} read${i.progress.requests === 1 ? "" : "s"}` : "";
  return `The agent is answering… ${Math.round(i.elapsed)} s${reads}`;
}

export function estimateLine(e: Estimate): string {
  const cost = e.dollars == null ? `cost unknown (${e.why})` : `about $${e.dollars.toFixed(e.dollars < 0.1 ? 3 : 2)}`;
  return `This comment runs on ${e.engine}${e.model ? ` (${e.model})` : ""}, which is billed: ${cost} for about ${e.input.toLocaleString()} tokens in. Send it?`;
}
