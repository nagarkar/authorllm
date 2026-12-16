import { useCallback, useEffect, useRef, useState } from "react";
import { request } from "./transport";
import {
  draftTarget, estimateLine, formsFile, groupThreads, loadCommentDraft, pollMs, saveCommentDraft, settled, waitingLine,
  type CommentDraft, type CommentItem, type Comments, type Estimate, type PostReply, type Thread,
} from "./commentThreads";

// The Browse view's paragraph comments (commentThreads.ts says where each
// piece of state lives). `useParaComments` reads the chapter's threads and
// owns the open comment box; `CardComments` paints one paragraph's threads
// and the box under its card; `EarlierComments` the threads whose paragraph
// has since been reworded, at the top of the chapter.

const shortWhen = (iso: string) => {
  const d = new Date(iso);
  if (isNaN(d.getTime())) return "";
  const p = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
};

export interface ParaComments {
  data: Comments | null;
  draft: CommentDraft | null;
  sending: boolean;
  acting: string;            // the comment a Retry or an Apply is running on
  error: string;
  errorOn: string;           // the comment the error is about ("" = the open box)
  confirm: Estimate | null;  // a billed engine's estimate, waiting for a yes
  open: (id: string, thread?: string) => void;
  type: (text: string) => void;
  cancel: () => void;
  send: (id: string, confirmed?: boolean) => Promise<void>;
  retry: (comment: string) => Promise<void>;
  apply: (comment: string) => Promise<void>;
}

export function useParaComments(ms: string, stem: string, active: boolean, onChapterChanged: () => void): ParaComments {
  const [data, setData] = useState<Comments | null>(null);
  const [draft, setDraft] = useState<CommentDraft | null>(null);
  const [sending, setSending] = useState(false);
  const [acting, setActing] = useState("");
  const [error, setError] = useState("");
  const [errorOn, setErrorOn] = useState("");
  const [confirm, setConfirm] = useState<Estimate | null>(null);
  const last = useRef<Comments | null>(null);
  const reload = useRef<() => void>(() => {});
  const changed = useRef(onChapterChanged);
  changed.current = onChapterChanged;
  const where = useRef({ms, stem});
  where.current = {ms, stem};

  // Another chapter or manuscript: its own threads and its own open box.
  useEffect(() => {
    last.current = null;
    setData(null);
    setError("");
    setConfirm(null);
    setDraft(loadCommentDraft(ms, stem));
  }, [ms, stem]);

  useEffect(() => {
    if (!ms || !stem || !active) return;
    let live = true;
    let timer = 0;
    const tick = async () => {
      window.clearTimeout(timer);
      try {
        const next = await request<Comments>("comments", {stem});
        if (!live) return;
        // An answer that edited the paragraph: the chapter is read again,
        // so the card comes back under its new text.
        if (settled(last.current, next).some(i => i.applied)) changed.current();
        last.current = next;
        setData(next);
        timer = window.setTimeout(tick, pollMs(next.running));
      } catch {
        // No export yet, or the server restarting: ask again later.
        if (live) timer = window.setTimeout(tick, pollMs(0));
      }
    };
    reload.current = () => { void tick(); };
    void tick();
    return () => { live = false; window.clearTimeout(timer); reload.current = () => {}; };
  }, [ms, stem, active]);

  const keep = useCallback((d: CommentDraft | null) => {
    setDraft(d);
    saveCommentDraft(where.current.ms, where.current.stem, d);
  }, []);
  const open = useCallback((id: string, thread = "") => {
    setError(""); setConfirm(null);
    setDraft(cur => {
      const next = cur && cur.id === id && cur.thread === thread ? cur : {id, thread, text: cur && cur.id === id ? cur.text : ""};
      saveCommentDraft(where.current.ms, where.current.stem, next);
      return next;
    });
  }, []);
  const type = useCallback((text: string) => {
    setDraft(cur => {
      if (!cur) return cur;
      const next = {...cur, text};
      saveCommentDraft(where.current.ms, where.current.stem, next);
      return next;
    });
  }, []);
  const cancel = useCallback(() => { setError(""); setConfirm(null); keep(null); }, [keep]);

  const send = useCallback(async (id: string, confirmed = false) => {
    const d = draft;
    if (!d || !d.text.trim()) return;
    setSending(true); setError(""); setErrorOn("");
    try {
      const r = await request<PostReply>("comment", {stem, id, text: d.text, thread: d.thread || undefined, confirmed});
      if ("needsConfirm" in r) { setConfirm(r.estimate); return; }
      setConfirm(null);
      keep(null);
      reload.current();
    } catch (err) { setError((err as Error).message); }
    finally { setSending(false); }
  }, [draft, stem, keep]);

  const act = useCallback(async (method: string, comment: string, edits: boolean) => {
    setActing(comment); setError(""); setErrorOn(comment);
    try {
      await request(method, {comment});
      if (edits) changed.current();
      reload.current();
    } catch (err) { setError((err as Error).message); }
    finally { setActing(""); }
  }, []);
  const retry = useCallback((comment: string) => act("commentRetry", comment, false), [act]);
  const apply = useCallback((comment: string) => act("commentApply", comment, true), [act]);

  return {data, draft, sending, acting, error, errorOn, confirm, open, type, cancel, send, retry, apply};
}

// The page's threads split by paragraph, and the paragraph the open box is on.
export function placeComments(c: ParaComments, sectionIds: string[]) {
  const threads = c.data?.threads ?? [];
  return {...groupThreads(threads, sectionIds), boxOn: draftTarget(c.draft, threads, sectionIds)};
}

async function copyText(text: string): Promise<boolean> {
  try { await navigator.clipboard.writeText(text); return true; } catch { /* not allowed here: the old way */ }
  try {
    const el = document.createElement("textarea");
    el.value = text;
    el.setAttribute("readonly", "");
    el.style.position = "fixed";
    el.style.opacity = "0";
    document.body.appendChild(el);
    el.select();
    const ok = document.execCommand("copy");
    el.remove();
    return ok;
  } catch { return false; }
}

function Prompt({text}: {text: string}) {
  // "Copied" is a moment, not a choice: not kept.
  const [said, setSaid] = useState("");
  return <div className="pc-prompt">
    <div className="pc-prompt-head">
      <span>Prompt for a Claude session</span>
      <button className="btn small-btn" onClick={async () => { setSaid(await copyText(text) ? "Copied" : "Select the text and copy it"); window.setTimeout(() => setSaid(""), 2500); }}>{said || "Copy"}</button>
    </div>
    <pre>{text}</pre>
  </div>;
}

function Item({i, c, onForms}: {i: CommentItem; c: ParaComments; onForms: (file: string) => void}) {
  const busy = c.acting === i.id;
  return <div className="pc-item">
    <div className="pc-q"><span className="pc-who">You · {shortWhen(i.at)}</span><p>{i.comment}</p></div>
    {i.state === "running" && <div className="pc-a wait" role="status"><span className="spin" />{waitingLine(i)}</div>}
    {i.state === "failed" && <div className="moved bad-note pc-row" role="alert">
      <span>{i.interrupted ? "The server stopped while the agent was answering; nothing was answered." : `The agent did not answer: ${i.error}`}</span>
      <button className="btn small-btn" disabled={busy} onClick={() => void c.retry(i.id)}>{busy ? "Sending…" : "Retry"}</button>
    </div>}
    {c.error && c.errorOn === i.id && <div className="moved bad-note" role="alert">{c.error}</div>}
    {i.state === "done" && <div className="pc-a">
      <span className="pc-who">Agent{i.finishedAt ? ` · ${shortWhen(i.finishedAt)}` : ""}</span>
      <p>{i.answer}</p>
      {i.outcome === "form" && i.formStaged && <div className="pc-note">
        A form is waiting for your ruling. <a href={i.formLink} onClick={e => { e.preventDefault(); onForms(i.formFile || formsFile(i.formLink)); }}>Resolve it on the Merge forms page</a>
      </div>}
      {i.proposed && !i.applied && <div className="pc-prop"><span className="pc-who">Proposed wording{i.reason ? ` · ${i.reason}` : ""}</span><p>{i.proposed}</p></div>}
      {i.outcome === "form" && !i.formStaged && !i.applied && <div className="moved pc-row">
        <span>{i.formWhy}{i.canApply ? " The proposed wording is above." : ""}</span>
        {i.canApply && <button className="btn small-btn" disabled={busy} onClick={() => void c.apply(i.id)}>{busy ? "Applying…" : "Apply as an inline edit"}</button>}
      </div>}
      {i.applied && <div className="pc-note ok">Edited inline: the paragraph now reads as proposed.
        <details><summary>Old and new text</summary>
          <span className="pc-who">Before</span><p className="pc-old">{i.applied.old}</p>
          <span className="pc-who">After</span><p>{i.applied.new}</p>
        </details>
      </div>}
      {i.generatedNote && <div className="moved">{i.generatedNote}</div>}
      {i.outcome === "chat" && <div className="pc-note">This needs a longer session than one paragraph. Paste this into a Claude session:</div>}
      {i.chatPrompt && <Prompt text={i.chatPrompt} />}
    </div>}
  </div>;
}

function Box({c, id, ordinal}: {c: ParaComments; id: string; ordinal: number}) {
  const d = c.draft;
  const box = useRef<HTMLTextAreaElement>(null);
  useEffect(() => { box.current?.focus(); }, []);
  if (!d) return null;
  const empty = !d.text.trim();
  return <div className="pc-box">
    <textarea ref={box} value={d.text} onChange={e => c.type(e.target.value)} rows={3}
      placeholder={d.thread ? "Add to this thread…" : "A comment or a question on this paragraph…"}
      aria-label={`${d.thread ? "Reply on" : "Comment on"} ¶ ${ordinal}`}
      onKeyDown={e => { if (e.key === "Enter" && (e.metaKey || e.ctrlKey) && !empty && !c.sending) void c.send(id); }} />
    {/* The buttons sit right under the box: on a phone the box fills the
        space above the keyboard but for room for one row (typingFocus.ts). */}
    <div className="edit-row">
      <button className="btn plain" onClick={c.cancel} disabled={c.sending}>Cancel</button>
      {!c.confirm && <button className="btn gen" onClick={() => void c.send(id)} disabled={empty || c.sending}>{c.sending ? "Sending…" : "Send"}</button>}
    </div>
    {c.error && !c.errorOn && <div className="moved bad-note" role="alert">{c.error}</div>}
    {c.confirm && <div className="moved pc-row" role="alert">
      <span>{estimateLine(c.confirm)}</span>
      <button className="btn small-btn" disabled={c.sending} onClick={() => void c.send(id, true)}>Yes, send</button>
    </div>}
    <span className="hint">The agent proposes a form by default; ask for an inline edit to have it made at once.</span>
    {!!c.data?.referenceProblems.length && <div className="moved">Reference material (reference.toml): {c.data.referenceProblems.join("; ")}</div>}
  </div>;
}

// Under one paragraph card: its threads, each with Reply, and the open box.
export function CardComments({c, id, ordinal, threads, boxOpen, onForms}: {
  c: ParaComments; id: string; ordinal: number; threads: Thread[]; boxOpen: boolean; onForms: (file: string) => void;
}) {
  if (!threads.length && !boxOpen) return null;
  const d = c.draft;
  return <div className="pc">
    {threads.map(t => {
      const waiting = t.items.some(i => i.state === "running");
      const replying = boxOpen && !!d && d.thread === t.id;
      return <div key={t.id} className="pc-thread">
        {t.items.map(i => <Item key={i.id} i={i} c={c} onForms={onForms} />)}
        {replying ? <Box c={c} id={id} ordinal={ordinal} />
          : !waiting && <button className="btn plain small-btn pc-reply" onClick={() => c.open(id, t.id)}>↩ Reply</button>}
      </div>;
    })}
    {boxOpen && d && !d.thread && <Box c={c} id={id} ordinal={ordinal} />}
  </div>;
}

// At the top of the chapter: threads whose paragraph has been reworded
// since, shown on the wording they were written on; and a half-typed
// comment whose paragraph is gone.
export function EarlierComments({c, threads, orphanDraft, onForms}: {
  c: ParaComments; threads: Thread[]; orphanDraft: boolean; onForms: (file: string) => void;
}) {
  if (!threads.length && !orphanDraft) return null;
  return <section className="card pc-earlier" aria-label="Comments on an earlier wording">
    <div className="card-head">Comments on an earlier wording</div>
    {orphanDraft && c.draft && <div className="moved pc-row">
      <span>Your unsent comment was on a paragraph that has since changed: “{c.draft.text}”. Comment on the paragraph as it now stands.</span>
      <button className="btn small-btn" onClick={c.cancel}>Discard</button>
    </div>}
    {threads.map(t => <div key={t.id} className="pc-thread">
      <p className="pc-old">{t.paragraphText}</p>
      {t.items.map(i => <Item key={i.id} i={i} c={c} onForms={onForms} />)}
    </div>)}
  </section>;
}
