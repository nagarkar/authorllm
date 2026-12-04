"""A Google Drive and Docs that keep real text at real indexes, in memory.

Docs hold tabs, each a list of units at the API's own UTF-16 indexes, so a
request at a wrong index changes the wrong text (or raises) the way it does
at Google. `files().create` with a .docx reads that file into ONE tab, which
is all Google makes of one. Behaviour the export depends on, measured
against the live API for nagarkar/authorllm#599: an import over a Doc with
tabs leaves one tab; a marker request eats the leading tab characters that
carry nesting; a new footnote begins with a space; deleting a tab deletes
its children; a page number field cannot be inserted; `files().copy` keeps
headers and footers. No network. Not a test itself.
"""
from __future__ import annotations

import copy
import itertools
import re
import zipfile
from xml.etree import ElementTree as ET

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
WP = "{http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing}"


class HttpError(Exception):
    def __init__(self, status: int, text: str = ""):
        super().__init__(f"HTTP {status} {text}")
        self.resp = type("R", (), {"status": status})()


class _Call:
    def __init__(self, run):
        self.execute = run


def _units(text: str) -> list[str]:
    data = text.encode("utf-16-le", "surrogatepass")
    return [data[i:i + 2].decode("utf-16-le", "surrogatepass")
            for i in range(0, len(data), 2)]


def _text(units) -> str:
    return "".join(units).encode("utf-16-le", "surrogatepass").decode("utf-16-le")


def _newline(style=None, bullet=None) -> dict:
    return {"c": "\n", "p": dict(style or {"namedStyleType": "NORMAL_TEXT"}),
            "b": bullet}


class Tab:
    def __init__(self, tab_id: str, title: str = "Tab 1"):
        self.id, self.title, self.parent = tab_id, title, None
        self.parts: dict[str, list[dict]] = {"": [{"sec": 1}, _newline()]}
        self.kind: dict[str, str] = {}      # segment id → footnote/header/footer
        self.style: dict = {}
        self.named: dict[str, dict] = {}
        self.objects: dict[str, dict] = {}
        self.lists: dict[str, dict] = {}

    def part_of(self, kind: str) -> str | None:
        return next((i for i, k in self.kind.items() if k == kind), None)


class FakeGoogle:
    def __init__(self):
        self.docs: dict[str, dict] = {}
        self.log: list[tuple] = []
        self.batches: list[tuple[str, list[dict]]] = []
        self._n = itertools.count(1)

    def new_id(self, kind: str) -> str:
        return f"{kind}{next(self._n)}"

    # ------------------------------------------------------------- Drive

    def files(self):
        return _Files(self)

    def comments(self):
        fake = self

        class _Comments:
            def list(self, fileId=None, pageToken=None, includeDeleted=False,
                     pageSize=100, fields=""):
                def run():
                    rows = fake.get(fileId)["comments"]
                    at = int(pageToken or 0)
                    reply = {"comments": [{"id": c} for c in rows[at:at + 2]]}
                    if at + 2 < len(rows):      # two to a page, to be paged
                        reply["nextPageToken"] = str(at + 2)
                    return reply
                return _Call(run)
        return _Comments()

    def get(self, doc_id: str) -> dict:
        if doc_id not in self.docs:
            raise HttpError(404, doc_id)
        return self.docs[doc_id]

    # -------------------------------------------------------------- Docs

    def documents(self):
        fake = self

        class _Documents:
            def get(self, documentId=None, includeTabsContent=False, **_):
                assert includeTabsContent
                return _Call(lambda: fake.render(documentId))

            def batchUpdate(self, documentId=None, body=None):
                return _Call(lambda: fake.update(documentId, body["requests"]))
        return _Documents()

    def render(self, doc_id: str) -> dict:
        tabs = self.get(doc_id)["tabs"]

        def branch(parent):
            return [{"tabProperties": {"tabId": t.id, "title": t.title,
                                       **({"parentTabId": parent} if parent else {})},
                     "documentTab": _render_tab(t),
                     "childTabs": branch(t.id)}
                    for t in tabs if t.parent == parent]
        return copy.deepcopy({"documentId": doc_id, "tabs": branch(None)})

    def update(self, doc_id: str, requests: list[dict]) -> dict:
        assert requests, "Google turns an empty batch away"
        doc = self.get(doc_id)
        work = copy.deepcopy(doc["tabs"])      # a batch is all or nothing
        self.batches.append((doc_id, requests))
        editor = _Editor(self, work)
        replies = []
        for n, request in enumerate(requests):
            (kind, value), = request.items()
            try:
                replies.append(getattr(editor, kind)(value) or {})
            except (AssertionError, IndexError, KeyError) as err:
                raise HttpError(400, f"request {n} {kind}: {err!r}") from err
        doc["tabs"] = work
        return {"replies": replies}

    # -- what a test asks

    def outline(self, doc_id: str) -> list[tuple[int, str]]:
        tabs = self.get(doc_id)["tabs"]

        def branch(parent, depth):
            return [x for t in tabs if t.parent == parent
                    for x in [(depth, t.title), *branch(t.id, depth + 1)]]
        return branch(None, 0)

    def tab(self, doc_id: str, title: str) -> Tab:
        return next(t for t in self.get(doc_id)["tabs"] if t.title == title)

    def paragraphs(self, doc_id: str, title: str, part: str = "") -> list[tuple]:
        """[(named style, text)] of a tab, objects as [note]/[picture]/#."""
        out, line = [], []
        for u in self.tab(doc_id, title).parts[part]:
            if u.get("c") == "\n":
                out.append((u["p"].get("namedStyleType"), _text(line)))
                line = []
            elif "c" in u:
                line.append(u["c"])
            elif "note" in u:
                line.append("[note]")
            elif "pic" in u:
                line.append("[picture]")
            elif "auto" in u:
                line.append("#")
        return [p for p in out if p[1].strip()]

    def styled(self, doc_id: str, title: str, key: str) -> str:
        """The characters of a tab that carry a text style."""
        return _text([u["c"] for u in self.tab(doc_id, title).parts[""]
                      if u.get("s", {}).get(key) and u["c"] != "\n"])

    def footer(self, doc_id: str, title: str) -> str:
        part = self.tab(doc_id, title).part_of("footer")
        return (" ".join(t for _, t in self.paragraphs(doc_id, title, part))
                if part else "")

    def marks(self, doc_id: str, title: str) -> list[str]:
        """Source of each picture behind a tab's text."""
        tab = self.tab(doc_id, title)
        part = tab.part_of("header")
        return [tab.objects[o]["uri"] for u in (tab.parts[part] if part else [])
                for o in u.get("pos", [])]


class _Files:
    def __init__(self, fake: FakeGoogle):
        self.fake = fake

    def _read(self, media) -> list[Tab]:
        return [read_docx(media._filename, self.fake)]

    def create(self, body=None, media_body=None, fields=None):
        def run():
            fake, mime = self.fake, (body or {}).get("mimeType", "")
            folder = mime.endswith(".folder")
            new = fake.new_id("folder" if folder else "doc")
            fake.log.append(("create", new, body["name"]))
            google = mime.endswith("google-apps.document")
            fake.docs[new] = {
                "name": body["name"], "comments": [], "mime": mime,
                "tabs": [] if not google else self._read(media_body)
                if media_body else [Tab(fake.new_id("t"))]}
            return {"id": new, "webViewLink": f"https://drive.example/{new}"}
        return _Call(run)

    def update(self, fileId=None, media_body=None, fields=None, body=None):
        def run():
            doc = self.fake.get(fileId)
            self.fake.log.append(("update", fileId, None))
            if doc["tabs"] and media_body is not None:
                doc["tabs"] = self._read(media_body)
            doc["name"] = (body or {}).get("name", doc["name"])
            return {"id": fileId, "webViewLink": f"https://drive.example/{fileId}"}
        return _Call(run)

    def copy(self, fileId=None, body=None, fields=None):
        def run():
            new = self.fake.new_id("doc")
            self.fake.docs[new] = {**copy.deepcopy(self.fake.get(fileId)),
                                   "name": body["name"], "comments": []}
            self.fake.log.append(("copy", new, fileId))
            return {"id": new}
        return _Call(run)

    def get(self, fileId=None, fields=None):
        def run():
            return {"id": fileId,
                    "trashed": self.fake.get(fileId).get("trashed", False)}
        return _Call(run)

    def delete(self, fileId=None):
        def run():
            self.fake.get(fileId)
            self.fake.log.append(("delete", fileId, None))
            del self.fake.docs[fileId]
        return _Call(run)


class _Editor:
    """One method per Docs API request the code may send."""

    def __init__(self, fake: FakeGoogle, tabs: list[Tab]):
        self.fake, self.tabs = fake, tabs

    def _tab(self, tab_id: str) -> Tab:
        found = [t for t in self.tabs if t.id == tab_id]
        assert found, f"no tab {tab_id}"
        return found[0]

    def _part(self, where: dict) -> list[dict]:
        return self._tab(where["tabId"]).parts[where.get("segmentId", "")]

    def _span(self, where: dict) -> tuple[list[dict], int, int]:
        part = self._part(where)
        start, end = where["startIndex"], where["endIndex"]
        assert 0 <= start < end <= len(part), (start, end, len(part))
        return part, start, end

    def _insert(self, where: dict, units: list[dict]) -> None:
        part, at = self._part(where), where["index"]
        floor = 0 if where.get("segmentId") else 1
        assert floor <= at < len(part), f"index {at} of {len(part)}"
        assert "t" not in part[at], "inside a table's own structure"
        part[at:at] = units

    # -- text

    def insertText(self, v):
        assert v["text"] and not re.search("[-]", v["text"])
        part, at = self._part(v["location"]), v["location"]["index"]
        end = next(u for u in part[at:] if u.get("c") == "\n")
        before = part[at - 1].get("s", {}) if at else {}
        self._insert(v["location"], [
            _newline(end["p"], end["b"]) if c == "\n" else
            {"c": c, "s": dict(before)} for c in _units(v["text"])])

    def deleteContentRange(self, v):
        part, start, end = self._span(v["range"])
        assert end < len(part), "the last newline stays"
        del part[start:end]

    def createFootnote(self, v):
        assert not v["location"].get("segmentId")
        tab = self._tab(v["location"]["tabId"])
        new = self.fake.new_id("fn")
        self._insert(v["location"], [{"note": new}])
        tab.kind[new] = "footnote"
        tab.parts[new] = [{"c": " ", "s": {}}, _newline()]
        return {"createFootnote": {"footnoteId": new}}

    def insertInlineImage(self, v):
        new = self.fake.new_id("img")
        assert v["uri"].startswith("https://"), v["uri"]
        self._tab(v["location"]["tabId"]).objects[new] = {
            "uri": v["uri"], "size": v.get("objectSize")}
        self._insert(v["location"], [{"pic": new}])

    def replaceImage(self, v):
        self._tab(v["tabId"]).objects[v["imageObjectId"]]["uri"] = v["uri"]

    def insertTable(self, v):
        row = [{"t": "row"}] + [x for _ in range(v["columns"])
                                for x in ({"t": "cell"}, _newline())]
        self._insert(v["location"], [_newline(), {"t": "table"},
                                     *[dict(u) for _ in range(v["rows"])
                                       for u in row], {"t": "end"}])

    def updateTableCellStyle(self, v):
        at = v["tableRange"]["tableCellLocation"]["tableStartLocation"]
        assert self._part(at)[at["index"]] == {"t": "table"}

    def updateTableColumnProperties(self, v):
        at = v["tableStartLocation"]
        assert self._part(at)[at["index"]] == {"t": "table"}

    # -- styles

    def updateTextStyle(self, v):
        part, start, end = self._span(v["range"])
        for u in part[start:end]:
            if "c" in u:
                _set(u.setdefault("s", {}), v["textStyle"], v["fields"])

    def _ends(self, where: dict) -> list[dict]:
        part, start, end = self._span(where)
        while part[end - 1].get("c") != "\n":
            end += 1
        return [u for u in part[start:end] if u.get("c") == "\n"]

    def updateParagraphStyle(self, v):
        for u in self._ends(v["range"]):
            _set(u["p"], v["paragraphStyle"], v["fields"])

    def deleteParagraphBullets(self, v):
        for u in self._ends(v["range"]):
            u["b"] = None

    def createParagraphBullets(self, v):
        part, start, end = self._span(v["range"])
        tab = self._tab(v["range"]["tabId"])
        new = self.fake.new_id("list")
        tab.lists[new] = {"preset": v["bulletPreset"]}
        begin = start
        while begin < end:
            stop = next(i for i in range(begin, len(part))
                        if part[i].get("c") == "\n")
            level = 0
            while part[begin].get("c") == "\t":
                del part[begin]
                level, stop, end = level + 1, stop - 1, end - 1
            part[stop]["b"] = {"listId": new, "nestingLevel": level}
            for key in ("indentStart", "indentFirstLine", "spacingMode"):
                part[stop]["p"].pop(key, None)
            begin = stop + 1

    def updateNamedStyle(self, v):
        style = v["namedStyle"]
        self._tab(v["tabId"]).named[style["namedStyleType"]] = style

    def updateDocumentStyle(self, v):
        _set(self._tab(v["tabId"]).style, v["documentStyle"], v["fields"])

    # -- headers and footers

    def createFooter(self, v):
        tab = self._tab(v["sectionBreakLocation"]["tabId"])
        assert not tab.part_of("footer"), "it has one"
        new = self.fake.new_id("ftr")
        tab.kind[new], tab.parts[new] = "footer", [_newline()]
        return {"createFooter": {"footerId": new}}

    def _drop(self, tab: Tab, part: str) -> None:
        del tab.kind[part], tab.parts[part]

    def deleteHeader(self, v):
        self._drop(self._tab(v["tabId"]), v["headerId"])

    def deleteFooter(self, v):
        self._drop(self._tab(v["tabId"]), v["footerId"])

    # -- tabs

    def addDocumentTab(self, v):
        tab = Tab(self.fake.new_id("t"), v["tabProperties"]["title"])
        self.tabs.append(tab)
        return {"addDocumentTab": {"tabProperties": {"tabId": tab.id}}}

    def updateDocumentTabProperties(self, v):
        props, fields = v["tabProperties"], v["fields"].split(",")
        tab = self._tab(props["tabId"])
        if "title" in fields:
            assert props["title"], "a tab has a title"
            tab.title = props["title"]
        if "parentTabId" in fields:
            tab.parent = props.get("parentTabId")
            up, deep = tab.parent, 0
            while up:
                up, deep = self._tab(up).parent, deep + 1
            assert deep <= 2, "tabs nest three deep"
        if "index" in fields:
            self.tabs.remove(tab)
            beside = [t for t in self.tabs if t.parent == tab.parent]
            assert props["index"] <= len(beside)
            at = (self.tabs.index(beside[props["index"]])
                  if props["index"] < len(beside) else len(self.tabs))
            self.tabs.insert(at, tab)

    def deleteTab(self, v):
        gone = [v["tabId"]]
        assert self._tab(v["tabId"])
        for t in gone:
            gone += [c.id for c in self.tabs if c.parent == t]
        self.tabs[:] = [t for t in self.tabs if t.id not in gone]
        assert self.tabs, "a Doc keeps one tab"


def _set(target: dict, values: dict, fields: str) -> None:
    for key in fields.split(","):
        if key in values:
            target[key] = values[key]
        else:
            target.pop(key, None)


# ---------------------------------------------------------------- reading back

def _render_part(tab: Tab, units: list[dict], base: int = 0) -> list[dict]:
    out, i = [], 0
    while i < len(units):
        if units[i].get("t") == "table":
            rows, start = [], i
            i += 1
            while units[i].get("t") != "end":
                if units[i].get("t") == "row":
                    rows.append({"tableCells": []})
                    i += 1
                    continue
                assert units[i]["t"] == "cell"
                begin, deep = i + 1, 0
                i += 1
                while deep or units[i].get("t") not in ("cell", "row", "end"):
                    deep += {"table": 1, "end": -1}.get(units[i].get("t"), 0)
                    i += 1
                rows[-1]["tableCells"].append({"content": _render_part(
                    tab, units[begin:i], base + begin), "tableCellStyle": {}})
            i += 1
            out.append({"startIndex": base + start, "endIndex": base + i,
                        "table": {"tableRows": rows, "tableStyle": {}}})
            continue
        if "sec" in units[i]:
            out.append({"endIndex": 1, "sectionBreak": {}})
            i += 1
            continue
        start, elements, held = i, [], []

        while True:
            u = units[i]
            at = {"startIndex": base + i, "endIndex": base + i + 1}
            if "c" in u:
                last = elements[-1] if elements else {}
                if last.get("textRun") and last["textRun"]["textStyle"] == u.get("s", {}):
                    last["textRun"]["content"].append(u["c"])
                    last["endIndex"] = base + i + 1
                else:
                    elements.append({**at, "textRun": {
                        "content": [u["c"]], "textStyle": u.get("s", {})}})
            elif "note" in u:
                elements.append({**at, "footnoteReference": {"footnoteId": u["note"]}})
            elif "pic" in u:
                elements.append({**at, "inlineObjectElement": {
                    "inlineObjectId": u["pic"]}})
            elif "auto" in u:
                elements.append({**at, "autoText": {"type": "PAGE_NUMBER"}})
            elif "math" in u:
                elements.append({**at, "equation": {}})
            held += u.get("pos", [])
            i += 1
            if u.get("c") == "\n":
                break
        for e in elements:
            if "textRun" in e:
                e["textRun"]["content"] = _text(e["textRun"]["content"])
        para = {"elements": elements, "paragraphStyle": dict(units[i - 1]["p"])}
        if units[i - 1]["b"]:
            para["bullet"] = dict(units[i - 1]["b"])
        if held:
            para["positionedObjectIds"] = held
        out.append({"startIndex": base + start, "endIndex": base + i,
                    "paragraph": para})
    return out


def _render_tab(tab: Tab) -> dict:
    parts = {kind: {i: {"content": _render_part(tab, tab.parts[i])}
                    for i, k in tab.kind.items() if k == kind}
             for kind in ("header", "footer", "footnote")}
    style = dict(tab.style)
    for kind in ("header", "footer"):
        if tab.part_of(kind):
            style[f"default{kind.title()}Id"] = tab.part_of(kind)
    return {
        "body": {"content": _render_part(tab, tab.parts[""])},
        "headers": parts["header"], "footers": parts["footer"],
        "footnotes": parts["footnote"], "documentStyle": style,
        "namedStyles": {"styles": list(tab.named.values())},
        "lists": {i: {"listProperties": {"nestingLevels": x["levels"]}}
                  for i, x in tab.lists.items() if "levels" in x},
        "inlineObjects": {i: {"inlineObjectProperties": {"embeddedObject": {
            "size": o.get("size"), "imageProperties": {"contentUri": o["uri"]}}}}
            for i, o in tab.objects.items()}}


# ------------------------------------------------------------------ .docx import

def read_docx(path: str, fake: FakeGoogle) -> Tab:
    """A Word file as Google's import shows it: one tab."""
    with zipfile.ZipFile(path) as z:
        files = {n: z.read(n) for n in z.namelist()}

    def xml(name):
        return ET.fromstring(files[name]) if name in files else None

    def rels(name):
        head, _, tail = name.rpartition("/")
        root = xml(f"{head}/_rels/{tail}.rels")
        return {r.get("Id"): r.get("Target") for r in (root if root is not None else [])}

    tab = Tab(fake.new_id("t"))
    tab.style = {"pageSize": {"width": {"magnitude": 612, "unit": "PT"}}}
    tab.named = {"HEADING_1": {"namedStyleType": "HEADING_1",
                               "textStyle": {"bold": True}, "paragraphStyle": {}}}
    numbering = xml("word/numbering.xml")
    abstract, nums = {}, {}
    for a in (numbering if numbering is not None else []):
        if a.tag == W + "abstractNum":
            levels = []
            for lvl in a.iter(W + "lvl"):
                fmt = lvl.find(W + "numFmt").get(W + "val")
                mark = lvl.find(W + "lvlText").get(W + "val")
                levels.append({"glyphSymbol": mark} if fmt == "bullet" else
                              {"glyphType": {"decimal": "DECIMAL", "lowerLetter": "ALPHA",
                                             "lowerRoman": "ROMAN"}.get(fmt, "DECIMAL"),
                               "glyphFormat": mark, "startNumber": 1})
            abstract[a.get(W + "abstractNumId")] = levels
        elif a.tag == W + "num":
            nums[a.get(W + "numId")] = a.find(W + "abstractNumId").get(W + "val")
    notes: dict[str, str] = {}

    def paragraph(p, links) -> list[dict]:
        out: list[dict] = []
        held: list[str] = []
        props = p.find(W + "pPr")
        name = props.find(W + "pStyle") if props is not None else None
        name = name.get(W + "val") if name is not None else ""
        m = re.fullmatch(r"Heading(\d)", name)
        style = {"namedStyleType": f"HEADING_{m[1]}" if m else
                 "TITLE" if name == "Title" else "NORMAL_TEXT"}
        field = False
        for node in p.iter():
            if node.tag == W + "instrText" and "PAGE" in (node.text or ""):
                out.append({"auto": 1})
                field = True
            elif node.tag == W + "fldSimple" and "PAGE" in node.get(W + "instr", ""):
                out.append({"auto": 1})
                field = True
            elif node.tag.endswith("}oMath"):
                out.append({"math": 1})
            elif node.tag == W + "r":
                rp = node.find(W + "rPr")
                look = {k: True for k, t in (("bold", "b"), ("italic", "i"))
                        if rp is not None and rp.find(W + t) is not None}
                for x in node:
                    if x.tag == W + "t" and not field:
                        out += [{"c": c, "s": dict(look)} for c in _units(x.text or "")]
                    elif x.tag == W + "tab":
                        out.append({"c": "\t", "s": {}})
                    elif x.tag == W + "footnoteReference":
                        out.append({"note": notes[x.get(W + "id")]})
                    elif x.tag == W + "drawing":
                        blip = next(x.iter(A + "blip"))
                        new = fake.new_id("img")
                        tab.objects[new] = {
                            "uri": f"https://pictures.example/{links[blip.get(R + 'embed')]}",
                            "size": {"width": {"magnitude": 100, "unit": "PT"}}}
                        if next(x.iter(WP + "anchor"), None) is not None:
                            held.append(new)
                        else:
                            out.append({"pic": new})
        bullet = None
        num = props.find(W + "numPr") if props is not None else None
        if num is not None:
            key = num.find(W + "numId").get(W + "val")
            if key in nums:
                tab.lists[f"n{key}"] = {"levels": abstract[nums[key]]}
                bullet = {"listId": f"n{key}",
                          "nestingLevel": int(num.find(W + "ilvl").get(W + "val"))}
        end = _newline(style, bullet)
        if held:
            end["pos"] = held
        return [*out, end]

    def blocks(root, links) -> list[dict]:
        out: list[dict] = []
        for node in root:
            if node.tag == W + "p":
                out += paragraph(node, links)
            elif node.tag == W + "tbl":
                out.append({"t": "table"})
                for row in node.findall(W + "tr"):
                    out.append({"t": "row"})
                    for cell in row.findall(W + "tc"):
                        out += [{"t": "cell"}, *blocks(cell, links)]
                out.append({"t": "end"})
        return out

    foot = xml("word/footnotes.xml")
    for note in (foot if foot is not None else []):
        if note.get(W + "type"):
            continue
        new = fake.new_id("fn")
        notes[note.get(W + "id")] = new
        tab.kind[new] = "footnote"
        tab.parts[new] = blocks(note, rels("word/footnotes.xml"))
    tab.parts[""] = [{"sec": 1}, *blocks(xml("word/document.xml").find(W + "body"),
                                         rels("word/document.xml"))]
    if tab.parts[""][-1].get("c") != "\n":
        tab.parts[""].append(_newline())
    for kind in ("header", "footer"):
        for name in sorted(files):
            if re.fullmatch(rf"word/{kind}\w*\.xml", name) and not tab.part_of(kind):
                new = fake.new_id(kind)
                tab.kind[new], tab.parts[new] = kind, blocks(xml(name), rels(name))
    return tab
