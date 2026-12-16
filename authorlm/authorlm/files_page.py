"""The Files page: browse a manuscript's folder and play what is in it.

`/files/<manuscript>/<path>` is a server-rendered page over the
manuscript's folder on disk: a folder lists its folders and files (name,
size, last change) and plays each audio file in place; a file shows by
its kind (audio and video play, an image shows, text shows as text) with
a link to the file itself. `/raw/<manuscript>/<path>` is the file's own
bytes, with HTTP ranges so a phone can seek; `?download=1` makes it a
file to keep. Read-only: nothing here writes.

- The address is the state: the manuscript and the path live in the URL,
  so a reload or a shared link opens the same folder or file. The page
  keeps nothing else.
- Only what is inside the manuscript's folder is reachable. A path that
  leaves it (`..`, an absolute path, a link pointing outside) and any
  name starting with a dot answer as not found.
- No script and no build step: plain HTML, so it opens the same on every
  browser the owner uses.
"""

from __future__ import annotations

import html
import mimetypes
from datetime import datetime
from pathlib import Path
from urllib.parse import quote, unquote

TEXT_SUFFIXES = {".md", ".txt", ".toml", ".json", ".csv", ".tsv", ".yaml",
                 ".yml", ".log", ".py", ".sh", ".css", ".js", ".xml", ".srt",
                 ".vtt", ".ini", ".cfg", ".tex", ".bib"}
TEXT_SHOWN_BYTES = 1_000_000

# The folder list's order. The choice is a personal setting, the same in
# every folder, so it lives in browser storage (localStorage, per origin)
# and survives a reload; the server always sends reading order by name,
# which is what a browser without scripts shows. Folders stay first.
_SORT_SCRIPT = """
(function(){
var list=document.querySelector('ul.list'),bar=document.querySelector('.sort');
if(!list||!bar)return;
var KEY='authorlm.files.sort',first={name:1,size:-1,date:-1},st={by:'name',dir:1};
try{var v=JSON.parse(localStorage.getItem(KEY));if(v&&first[v.by]&&(v.dir===1||v.dir===-1))st=v;}catch(e){}
function apply(){
var rows=[].slice.call(list.children);
rows.sort(function(a,b){
var f=(+b.dataset.dir)-(+a.dataset.dir);if(f)return f;
var c=st.by==='name'?0:(+a.dataset[st.by])-(+b.dataset[st.by]);
return (c||((+a.dataset.name)-(+b.dataset.name)))*st.dir;});
rows.forEach(function(r){list.appendChild(r);});
[].forEach.call(bar.querySelectorAll('button'),function(b){
var on=b.dataset.by===st.by;b.setAttribute('aria-pressed',on?'true':'false');
b.textContent=b.dataset.label+(on?(st.dir>0?' \u2191':' \u2193'):'');});}
bar.addEventListener('click',function(e){
var b=e.target.closest('button');if(!b)return;
st=b.dataset.by===st.by?{by:st.by,dir:-st.dir}:{by:b.dataset.by,dir:first[b.dataset.by]};
try{localStorage.setItem(KEY,JSON.stringify(st));}catch(e){}
apply();});
apply();})();
"""

_STYLE = """
:root{color-scheme:light dark;--bg:#faf8f3;--fg:#22201c;--dim:#6b665d;--line:#e2ddd2;--card:#fff;--link:#1d4f91}
@media(prefers-color-scheme:dark){:root{--bg:#1c1b19;--fg:#e8e4dc;--dim:#a39d92;--line:#35322d;--card:#252320;--link:#8ab4f0}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:16px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif}
main{max-width:52rem;margin:0 auto;padding:1rem}
header{display:flex;align-items:center;gap:.6rem;margin-bottom:.6rem}
header img{width:32px;height:32px;border-radius:7px}
header a.home{font-weight:600;color:var(--fg);text-decoration:none}
a{color:var(--link)}
nav.crumbs{font-size:1.05rem;margin:.4rem 0 1rem;overflow-wrap:anywhere}
nav.crumbs a{text-decoration:none;padding:.35rem .1rem;display:inline-block}
ul.list{list-style:none;margin:0;padding:0;border:1px solid var(--line);border-radius:10px;background:var(--card)}
ul.list li{border-top:1px solid var(--line);padding:.15rem .8rem .5rem}
ul.list li:first-child{border-top:0}
ul.list a.row{display:flex;gap:.6rem;align-items:baseline;padding:.6rem 0 .2rem;text-decoration:none;color:var(--fg);min-height:44px}
ul.list a.row .name{flex:1;overflow-wrap:anywhere;color:var(--link)}
ul.list a.row .meta{color:var(--dim);font-size:.85rem;white-space:nowrap}
audio,video{width:100%;margin:.2rem 0}
img.shown{max-width:100%;height:auto;border-radius:8px}
pre.text{white-space:pre-wrap;overflow-wrap:anywhere;background:var(--card);border:1px solid var(--line);border-radius:10px;padding:1rem;font:14px/1.5 ui-monospace,Menlo,monospace}
p.note{color:var(--dim)}
.sort{display:flex;flex-wrap:wrap;gap:.4rem;align-items:center;margin:0 0 .6rem;color:var(--dim);font-size:.9rem}
.sort button{font:inherit;min-height:44px;padding:.4rem .9rem;border:1px solid var(--line);border-radius:8px;background:var(--card);color:var(--fg);cursor:pointer}
.sort button[aria-pressed=true]{border-color:var(--link);color:var(--link);font-weight:600}
a.btn{display:inline-block;padding:.6rem 1rem;border:1px solid var(--line);border-radius:8px;background:var(--card);text-decoration:none;margin:.3rem .5rem .8rem 0}
"""


def content_type(path: Path) -> str:
    """The type a browser is told for `path`: text kinds as UTF-8 text."""
    suffix = path.suffix.lower()
    if suffix in TEXT_SUFFIXES:
        return "text/plain; charset=utf-8"
    if suffix in {".html", ".htm"}:
        return "text/html; charset=utf-8"
    if suffix == ".m4b":
        return "audio/mp4"
    return mimetypes.guess_type(path.name)[0] or "application/octet-stream"


def kind_of(path: Path) -> str:
    """`audio`, `video`, `image`, `text`, `page` (an HTML file) or `other`."""
    kind = content_type(path)
    for name in ("audio", "video", "image"):
        if kind.startswith(name + "/"):
            return name
    if kind.startswith("text/plain"):
        return "text"
    if kind.startswith("text/html"):
        return "page"
    return "other"


def resolve(root: Path, rel: str) -> Path | None:
    """The file or folder `rel` names inside `root`, or None when it does
    not exist, has a dot name on the way, or lies outside the folder."""
    parts = [p for p in unquote(rel).split("/") if p]
    if any(p.startswith(".") or "\\" in p for p in parts):
        return None
    base = root.resolve()
    target = base.joinpath(*parts).resolve()
    if target != base and base not in target.parents:
        return None
    return target if target.exists() else None


def split_url(path: str) -> tuple[str, str]:
    """(`manuscript`, `path inside it`) from the part of the URL after
    `/files/` or `/raw/`."""
    name, _, rel = path.partition("/")
    return unquote(name), rel


def _size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return ""


def _when(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")


def _href(prefix: str, name: str, parts: list[str], slash: bool = False) -> str:
    tail = "/".join(quote(p, safe="") for p in parts)
    return f"/{prefix}/{quote(name, safe='')}/{tail}" + ("/" if slash and tail else "")


def _natural(name: str) -> list:
    out, digits = [], ""
    for ch in name.lower():
        if ch.isdigit():
            digits += ch
            continue
        if digits:
            out.append((0, int(digits), ""))
            digits = ""
        out.append((1, 0, ch))
    if digits:
        out.append((0, int(digits), ""))
    return out


def entries(folder: Path) -> list[Path]:
    """What a folder lists: folders first, then files, each in reading
    order (2 before 10); dot names left out."""
    shown = [p for p in folder.iterdir() if not p.name.startswith(".")]
    return sorted(shown, key=lambda p: (not p.is_dir(), _natural(p.name)))


def _page(name: str, parts: list[str], body: str) -> str:
    esc = html.escape
    crumbs = [f'<a href="{_href("files", name, [])}">{esc(name)}</a>']
    for i, part in enumerate(parts):
        crumbs.append(f'<a href="{_href("files", name, parts[:i + 1])}">{esc(part)}</a>')
    title = esc(" / ".join([name, *parts]))
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Files · {title}</title>
<link rel="icon" href="/favicon.ico" sizes="any">
<link rel="icon" type="image/png" sizes="32x32" href="/favicon-32.png">
<link rel="apple-touch-icon" href="/apple-touch-icon.png">
<style>{_STYLE}</style></head>
<body><main>
<header><img src="/icon-192.png" alt=""><a class="home" href="/#{quote(name, safe='')}">AuthorLM</a><span>Files</span></header>
<nav class="crumbs" aria-label="Folder">{" / ".join(crumbs)}</nav>
{body}
</main></body></html>"""


def _folder_body(name: str, parts: list[str], folder: Path) -> str:
    esc = html.escape
    rows = []
    for at, p in enumerate(entries(folder)):
        sub = [*parts, p.name]
        try:
            st = p.stat()
        except OSError:
            continue
        if p.is_dir():
            try:
                count = sum(1 for c in p.iterdir() if not c.name.startswith("."))
            except OSError:
                count = 0
            rows.append(f'<li data-dir="1" data-name="{at}" data-size="{count}" '
                        f'data-date="{int(st.st_mtime)}">'
                        f'<a class="row" href="{_href("files", name, sub)}">'
                        f'<span class="name">📁 {esc(p.name)}</span>'
                        f'<span class="meta">{count} item{"" if count == 1 else "s"}</span></a></li>')
            continue
        player = ""
        if kind_of(p) == "audio":
            player = (f'<audio controls preload="none" '
                      f'src="{_href("raw", name, sub)}"></audio>')
        rows.append(f'<li data-dir="0" data-name="{at}" data-size="{st.st_size}" '
                    f'data-date="{int(st.st_mtime)}">'
                    f'<a class="row" href="{_href("files", name, sub)}">'
                    f'<span class="name">{esc(p.name)}</span>'
                    f'<span class="meta">{_size(st.st_size)} · {_when(st.st_mtime)}</span></a>'
                    f'{player}</li>')
    if not rows:
        return '<p class="note">This folder is empty.</p>'
    buttons = "".join(
        f'<button type="button" data-by="{by}" data-label="{label}" '
        f'aria-pressed="false">{label}</button>'
        for by, label in (("name", "Name"), ("size", "Size"), ("date", "Date")))
    return (f'<div class="sort" role="group" aria-label="Sort by">Sort by {buttons}</div>'
            f'<ul class="list">{"".join(rows)}</ul>'
            f'<script>{_SORT_SCRIPT}</script>')


def _file_body(name: str, parts: list[str], file: Path) -> str:
    esc = html.escape
    raw = _href("raw", name, parts)
    st = file.stat()
    kind = kind_of(file)
    out = [f'<p class="note">{_size(st.st_size)} · changed {_when(st.st_mtime)}</p>']
    if kind == "audio":
        out.append(f'<audio controls preload="metadata" src="{raw}"></audio>')
    elif kind == "video":
        out.append(f'<video controls preload="metadata" src="{raw}"></video>')
    elif kind == "image":
        out.append(f'<img class="shown" src="{raw}" alt="{esc(file.name)}">')
    out.append(f'<p><a class="btn" href="{raw}">Open the file itself</a>'
               f'<a class="btn" href="{raw}?download=1">⤓ Download</a></p>')
    if kind == "text":
        with file.open("rb") as fh:
            data = fh.read(TEXT_SHOWN_BYTES)
        if st.st_size > TEXT_SHOWN_BYTES:
            out.append(f'<p class="note">Showing the first {_size(TEXT_SHOWN_BYTES)}.</p>')
        out.append(f'<pre class="text">{esc(data.decode("utf-8", "replace"))}</pre>')
    return "".join(out)


def page(name: str, root: Path, rel: str) -> str | None:
    """The page for `rel` inside the manuscript `name` whose folder is
    `root`, or None when there is nothing to show there."""
    target = resolve(root, rel)
    if target is None:
        return None
    parts = list(target.relative_to(root.resolve()).parts)
    body = (_folder_body(name, parts, target) if target.is_dir()
            else _file_body(name, parts, target))
    return _page(name, parts, body)


def raw_file(root: Path, rel: str) -> Path | None:
    """The file `rel` names inside `root`, or None (a folder is not a file)."""
    target = resolve(root, rel)
    return target if target is not None and target.is_file() else None
