"""A Google Doc tab set in the manuscript's own publishing format.

A manuscript whose export setting `publishing_format` names a stylesheet
(`publishing_format.py`) has every tab `doc push` writes set in it: the
page and its margins, the face, sizes and spacing of the body and heading
styles, and each list item's indent. `gdocs.apply_tab_spacing` calls
`apply` after every content write, because imported content arrives in
Google's defaults.

Only what differs is written, so a tab already in the format takes no
write and its revision does not move. Type and spacing live in the tab's
named styles, so text typed in the Doc later takes them too. `doc pull`
reads the tab as markdown and sees none of it.
"""

from __future__ import annotations


def _pt(value) -> float | None:
    if not isinstance(value, dict):
        return None
    return float(value.get("magnitude", 0))


def _dim(points: float) -> dict:
    return {"magnitude": points, "unit": "PT"}


def _near(a, b) -> bool:
    return a is not None and b is not None and abs(float(a) - float(b)) < 0.01


def _page_request(have: dict, tab_id: str, style: dict) -> list[dict]:
    want: dict = {}
    if style.get("page"):
        w, h = style["page"]
        size = have.get("pageSize", {})
        if not (_near(_pt(size.get("width")), w)
                and _near(_pt(size.get("height")), h)):
            want["pageSize"] = {"width": _dim(w), "height": _dim(h)}
    for side, points in (style.get("margins") or {}).items():
        key = "margin" + side.capitalize()
        if not _near(_pt(have.get(key)), points):
            want[key] = _dim(points)
    if not want:
        return []
    return [{"updateDocumentStyle": {
        "tabId": tab_id, "documentStyle": want,
        "fields": ",".join(sorted(want))}}]


def _named_requests(tab: dict, tab_id: str, style: dict) -> list[dict]:
    named = {n.get("namedStyleType"): n
             for n in tab.get("namedStyles", {}).get("styles", [])}
    before = style.get("heading_space_before")
    # kind -> (size, space above, is a heading)
    wanted: dict = {"NORMAL_TEXT": (style.get("size"), 0, False)}
    for level in (1, 2, 3):
        points = (style.get("headings") or {}).get(level)
        if points or before is not None:
            wanted[f"HEADING_{level}"] = (points, before, True)
    out = []
    for kind, (points, above, heading) in wanted.items():
        now = named.get(kind, {})
        text, para = now.get("textStyle", {}), now.get("paragraphStyle", {})
        new_text: dict = {}
        new_para: dict = {}
        font = style.get("font")
        if font and text.get("weightedFontFamily", {}).get(
                "fontFamily") != font:
            new_text["weightedFontFamily"] = {"fontFamily": font,
                                              "weight": 400}
        if points and not _near(_pt(text.get("fontSize")), points):
            new_text["fontSize"] = _dim(points)
        if heading:
            # As the Word and PDF copies set them: bold, in the text's colour.
            if not text.get("bold"):
                new_text["bold"] = True
            colour = text.get("foregroundColor", {}).get("color", {}).get(
                "rgbColor")
            if colour is None or any(colour.values()):
                new_text["foregroundColor"] = {"color": {"rgbColor": {}}}
        if style.get("line_spacing") and not _near(
                para.get("lineSpacing"), style["line_spacing"]):
            new_para["lineSpacing"] = style["line_spacing"]
        # Google leaves a zero out of what it returns.
        if above is not None and not _near(_pt(para.get("spaceAbove")) or 0,
                                           above):
            new_para["spaceAbove"] = _dim(above)
        after = style.get("space_after")
        if after is not None and not _near(_pt(para.get("spaceBelow")) or 0,
                                           after):
            new_para["spaceBelow"] = _dim(after)
        if new_text or new_para:
            out.append({"updateNamedStyle": {
                "tabId": tab_id,
                "namedStyle": {"namedStyleType": kind, "textStyle": new_text,
                               "paragraphStyle": new_para},
                "fields": ",".join(
                    ["namedStyleType", *(f"textStyle.{k}" for k in new_text),
                     *(f"paragraphStyle.{k}" for k in new_para)])}})
    return out


def _paragraph_requests(tab: dict, tab_id: str, style: dict) -> list[dict]:
    """Per paragraph, what a named style cannot carry: a heading's own
    spacing (a heading keeps the spacing it was written with) and a list
    item's indent."""
    step = style.get("list_indent")
    hang = min(step, 13.0) if step else 0
    before, after = style.get("heading_space_before"), style.get("space_after")
    line = style.get("line_spacing")
    runs: list[list] = []   # [start, end, key, paragraphStyle]
    for item in tab.get("body", {}).get("content", []):
        para = item.get("paragraph")
        start, end = item.get("startIndex", 0), item.get("endIndex", 0)
        if not para or not end or end <= start:
            continue
        now = para.get("paragraphStyle", {})
        want: dict = {}
        if step and "bullet" in para:
            at = step * (int(para["bullet"].get("nestingLevel", 0)) + 1)
            if not (_near(_pt(now.get("indentStart")), at)
                    and _near(_pt(now.get("indentFirstLine")), at - hang)):
                want = {"indentStart": _dim(at),
                        "indentFirstLine": _dim(at - hang)}
        elif str(now.get("namedStyleType", "")).startswith("HEADING_") and (
                before is not None or after is not None):
            if before is not None and not _near(_pt(now.get("spaceAbove")),
                                                before):
                want["spaceAbove"] = _dim(before)
            if after is not None and not _near(_pt(now.get("spaceBelow")),
                                               after):
                want["spaceBelow"] = _dim(after)
            if line and not _near(now.get("lineSpacing"), line):
                want["lineSpacing"] = line
        if not want:
            continue
        key = repr(sorted(want.items(), key=lambda kv: kv[0]))
        if runs and runs[-1][1] == start and runs[-1][2] == key:
            runs[-1][1] = end
        else:
            runs.append([start, end, key, want])
    return [{"updateParagraphStyle": {
        "range": {"tabId": tab_id, "startIndex": start, "endIndex": end},
        "paragraphStyle": want, "fields": ",".join(sorted(want))}}
        for start, end, _key, want in runs]


def requests(tab: dict, tab_id: str, style: dict) -> list[dict]:
    """The Docs requests that bring one tab (a `documentTab` as Google
    returns it) to `style` (`publishing_format.doc_tab_style`)."""
    return (_page_request(tab.get("documentStyle", {}), tab_id, style)
            + _named_requests(tab, tab_id, style)
            + _paragraph_requests(tab, tab_id, style))


def apply(docs_service, master_id: str, tab_id: str, style: dict,
          chain: dict | None = None) -> int:
    """Set one tab in the format. Returns the number of requests sent."""
    from . import gdocs

    doc = gdocs._execute(docs_service.documents().get(
        documentId=master_id, includeTabsContent=True))

    def find(tabs):
        for tab in tabs:
            if tab.get("tabProperties", {}).get("tabId") == tab_id:
                return tab.get("documentTab", {})
            found = find(tab.get("childTabs", []))
            if found is not None:
                return found
        return None

    tab = find(doc.get("tabs", []))
    sent = requests(tab, tab_id, style) if tab else []
    if chain is not None and chain.get("rev") != doc.get("revisionId"):
        chain["rev"] = None  # someone else wrote since: the chain breaks
    if sent:
        body: dict = {"requests": sent}
        if chain and chain.get("rev"):
            body["writeControl"] = {"requiredRevisionId": chain["rev"]}
        reply = gdocs._execute(docs_service.documents().batchUpdate(
            documentId=master_id, body=body))
        if chain is not None:
            chain["rev"] = (gdocs._written_revision(reply)
                            if chain.get("rev") else None)
    return len(sent)
