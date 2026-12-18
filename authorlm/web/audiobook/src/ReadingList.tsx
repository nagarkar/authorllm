import { add, move, remove } from "./readList";

// The reading list's panel, above the player (readList.ts says what it is
// and where it is kept). Up and down arrows reorder: they work the same
// with a finger and a mouse.
export function ReadList({chapters, list, reading, current, note, onList, onRead, onStop, onClose}: {
  chapters: {stem: string; title: string}[]; list: string[]; reading: boolean; current: string; note: string;
  onList: (list: string[]) => void; onRead: (from: string) => void; onStop: () => void; onClose: () => void;
}) {
  const title = (stem: string) => chapters.find(c => c.stem === stem)?.title || stem;
  const rest = chapters.filter(c => !list.includes(c.stem));
  return (
    <div className="readlist" role="group" aria-label="Reading list">
      <div className="readlist-head">
        <strong>Reading list</strong>
        <span className="readlist-sub">{list.length ? `${list.length} chapter${list.length === 1 ? "" : "s"}, read in this order` : "Add the chapters to read, in order."}</span>
        <button className="chip" onClick={onClose} aria-label="Close the reading list">Close</button>
      </div>
      {list.length > 0 && <ol className="readlist-items">
        {list.map((stem, i) => (
          <li key={stem} className={reading && stem === current ? "on" : ""}>
            <span className="readlist-title">{title(stem)}{reading && stem === current ? " · reading" : ""}</span>
            <button className="nav" onClick={() => onList(move(list, i, -1))} disabled={i === 0} aria-label={`Move ${title(stem)} up`}>↑</button>
            <button className="nav" onClick={() => onList(move(list, i, 1))} disabled={i === list.length - 1} aria-label={`Move ${title(stem)} down`}>↓</button>
            <button className="nav" onClick={() => onRead(stem)} aria-label={`Read from ${title(stem)}`}>▶</button>
            <button className="nav" onClick={() => onList(remove(list, stem))} aria-label={`Take ${title(stem)} off the list`}>✕</button>
          </li>
        ))}
      </ol>}
      <div className="readlist-row">
        {rest.length > 0 && <select id="readlist-add" value="" aria-label="Add a chapter to the reading list"
          onChange={e => onList(add(list, e.target.value))}>
          <option value="">Add a chapter…</option>
          {rest.map(c => <option key={c.stem} value={c.stem}>{c.title}</option>)}
        </select>}
        {rest.length > 0 && <button className="chip" onClick={() => onList([...list, ...rest.map(c => c.stem)])}>Add all</button>}
        {list.length > 0 && <button className="chip" onClick={() => onList([])}>Clear</button>}
      </div>
      <div className="readlist-row">
        <button className="chip on" disabled={!list.length} onClick={() => onRead(list[0])}>Read from the start</button>
        {reading && <button className="chip" onClick={onStop}>Stop at the end of this chapter</button>}
      </div>
      {note && <div className="readlist-note" role="status">{note}</div>}
    </div>
  );
}
