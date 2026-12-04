"""Export files on the author's Drive: the export Doc and per-output uploads.

Both remember their Drive ids in the manuscript's `metadata.gdocs` and replace
the same file in place on every later run; a file deleted in Drive is created
anew. An upload as a Google Doc gets a tab per file of the export
(`upload_doc`, which `doc_tabs` writes), and stops before it would replace a
Doc that holds readers' comments or suggestions. `export` below this module
writes the files locally and knows nothing of Drive or of that metadata;
`export_manuscript` is the one workflow that wraps its local half, because the
name of the last combined file is kept beside the Doc id even when no service
is given.
"""

from __future__ import annotations

from pathlib import Path

from .db import Database
from .export import (DOCX_MIME, DocPage, build_docx, load_settings,
                     set_setting, write_combined_export)
from .gdocs import (GDOC_MIME, _ensure_folder, _execute, _mapping,
                    _save_mapping, parse_doc_id)

EXPORT_KEY = "_export"  # metadata.gdocs key; '_' keeps reconcile/pull away


def _doc_gone(err: Exception) -> bool:
    return getattr(getattr(err, "resp", None), "status", None) == 404


def export_manuscript(db: Database, manuscript: dict, service=None,
                      title: str | None = None) -> dict:
    """Write the combined markdown to _exports/
    (`export.write_combined_export`) and, given a Drive service, build it
    to DOCX with pandoc and create-or-update the manuscript's single
    export Doc from that.
    Drive turns Word equations, footnotes, and images into native Doc
    objects — none of which the markdown importer carries
    (docs/doc-bridge-markdown-vs-docx.md). A Doc the author deleted by
    hand is recreated (transient artifacts carry no history)."""
    meta = _mapping(db, manuscript)
    entry = meta.setdefault("gdocs", {}).setdefault(EXPORT_KEY, {})
    local = write_combined_export(manuscript, title,
                                  stale=entry.get("local_file"))
    path = Path(local["path"])
    doc_title = local["doc_title"]
    entry["local_file"] = path.name

    result = {**local, "doc_id": None, "url": None, "created": False}
    if service is not None:
        import shutil

        from googleapiclient.http import MediaFileUpload

        if shutil.which("pandoc") is None:
            raise RuntimeError("pandoc is required to build the export Doc "
                               "— brew install pandoc")
        docx_path = path.with_suffix(".docx")
        build_docx(manuscript, path, docx_path, load_settings(manuscript))
        media = MediaFileUpload(str(docx_path), mimetype=DOCX_MIME)
        if entry.get("doc_id"):
            try:
                _execute(service.files().update(fileId=entry["doc_id"],
                                       media_body=media))
            except Exception as err:
                if not _doc_gone(err):
                    raise
                entry["doc_id"] = None  # deleted in Drive — recreate below
        if not entry.get("doc_id"):
            created = _execute(service.files().create(
                body={"name": doc_title, "mimeType": GDOC_MIME,
                      "parents": [_ensure_folder(manuscript, meta, service)]},
                media_body=media, fields="id",
            ))
            entry["doc_id"] = created["id"]
            result["created"] = True
        result["doc_id"] = entry["doc_id"]
        result["url"] = f"https://docs.google.com/document/d/{entry['doc_id']}/edit"
    _save_mapping(db, manuscript, meta)
    return result


UPLOADS_KEY = "_uploads"    # metadata.gdocs key: output name → Drive file
UPLOAD_MIME = {".pdf": "application/pdf", ".epub": "application/epub+zip",
               ".md": "text/markdown", ".docx": DOCX_MIME,
               ".txt": "text/plain"}


def upload_export(db: Database, manuscript: dict, path: Path, service,
                  as_doc: bool = False, drive_id: str | None = None) -> dict:
    """Put one export file on the author's Drive, in the manuscript's
    folder, and remember its id per output (`metadata.gdocs._uploads`,
    beside the export Doc's `_export`): the next upload of the same file
    replaces it in place — same id, same link. A file deleted in Drive is
    created anew. `as_doc` converts a DOCX to a Google Doc (a separate
    Drive file from the plain .docx); `drive_id` adopts a file already on
    Drive (one uploaded by hand) as this output's target."""
    from googleapiclient.http import MediaFileUpload

    path = Path(path)
    if as_doc and path.suffix != ".docx":
        raise ValueError("--as-doc converts a DOCX to a Google Doc; this "
                         f"export is {path.suffix.lstrip('.')}")
    mime = UPLOAD_MIME.get(path.suffix, "application/octet-stream")
    key = path.name + (" (Google Doc)" if as_doc else "")
    meta = _mapping(db, manuscript)
    uploads = meta.setdefault("gdocs", {}).setdefault(UPLOADS_KEY, {})
    entry = uploads.setdefault(key, {})
    if drive_id:
        entry["file_id"] = drive_id
    media = MediaFileUpload(str(path), mimetype=mime, resumable=False)
    created, info = False, None
    if entry.get("file_id"):
        try:
            info = _execute(service.files().update(
                fileId=entry["file_id"], media_body=media,
                fields="id,webViewLink"))
        except Exception as err:
            if not _doc_gone(err):
                raise
            entry["file_id"] = None  # deleted in Drive — create below
    if not entry.get("file_id"):
        body = {"name": path.stem if as_doc else path.name,
                "parents": [_ensure_folder(manuscript, meta, service)]}
        if as_doc:
            body["mimeType"] = GDOC_MIME
        info = _execute(service.files().create(body=body, media_body=media,
                                      fields="id,webViewLink"))
        entry["file_id"] = info["id"]
        created = True
    entry["as_doc"] = as_doc
    _save_mapping(db, manuscript, meta)
    fid = entry["file_id"]
    url = (f"https://docs.google.com/document/d/{fid}/edit" if as_doc
           else (info or {}).get("webViewLink")
           or f"https://drive.google.com/file/d/{fid}/view")
    return {"file_id": fid, "url": url, "created": created, "name": key}


# ------------------------------------------------------- Google Doc uploads

def _doc_url(doc_id: str) -> str:
    return f"https://docs.google.com/document/d/{doc_id}/edit"


def reader_marks(service, doc_id: str, docs_service=None) -> dict[str, int]:
    """What readers have left on a Doc: every comment (a resolved one
    too: its words are the reader's) and, given a Docs service, every
    suggested edit. Empty for a Doc deleted in Drive."""
    found = {"comment": 0, "suggestion": 0}
    token = None
    try:
        while True:
            reply = _execute(service.comments().list(
                fileId=doc_id, pageToken=token, includeDeleted=False,
                pageSize=100, fields="nextPageToken,comments(id)"))
            found["comment"] += len(reply.get("comments", []))
            token = reply.get("nextPageToken")
            if not token:
                break
        if docs_service is not None:
            ids: set[str] = set()

            def walk(node) -> None:
                if isinstance(node, list):
                    for item in node:
                        walk(item)
                elif isinstance(node, dict):
                    for key, value in node.items():
                        if key in ("suggestedInsertionIds",
                                   "suggestedDeletionIds"):
                            ids.update(value)
                        elif key.startswith("suggested") and isinstance(value, dict):
                            ids.update(value)
                        else:
                            walk(value)

            walk(_execute(docs_service.documents().get(
                documentId=doc_id, includeTabsContent=True)))
            found["suggestion"] = len(ids)
    except Exception as err:
        if not _doc_gone(err):
            raise
    return {kind: n for kind, n in found.items() if n}


def _guard_readers(service, doc_id: str, docs_service, force: bool) -> str:
    """Stop before a Doc that holds readers' comments is replaced. With
    `force`, what was overridden, in words ("" when nothing was)."""
    marks = reader_marks(service, doc_id, docs_service)
    if not marks:
        return ""
    words = " and ".join(f"{n} {kind}{'s' if n > 1 else ''}"
                         for kind, n in marks.items())
    if not force:
        raise ValueError(
            f"the Doc has {words} from its readers, and replacing its text "
            f"takes away the passages they are attached to: {_doc_url(doc_id)} "
            "Nothing on Drive was changed. Read them first; --force replaces "
            "the Doc anyway")
    return f"replaced a Doc with {words} (--force)"


def stored_doc(db: Database, manuscript: dict, name: str) -> str | None:
    """The Drive id remembered for an export's Google Doc."""
    uploads = _mapping(db, manuscript).get("gdocs", {}).get(UPLOADS_KEY, {})
    return uploads.get(f"{name} (Google Doc)", {}).get("file_id")


def upload_doc(db: Database, manuscript: dict, path: Path, service,
               docs_service=None, pages: list[DocPage] | None = None,
               doc_build: str | None = None, watermark: str | None = None,
               drive_id: str | None = None, force: bool = False,
               name: str | None = None) -> dict:
    """`_put_doc`, then the Doc's own name when one is given (`--doc-name`).
    Without it the Doc keeps the name it has."""
    up = _put_doc(db, manuscript, path, service, docs_service, pages,
                  doc_build, watermark, drive_id, force)
    name = " ".join((name or "").split())
    if name:
        _execute(service.files().update(fileId=up["file_id"],
                                        body={"name": name}, fields="id"))
    return up


def _put_doc(db: Database, manuscript: dict, path: Path, service,
             docs_service, pages: list[DocPage] | None,
             doc_build: str | None, watermark: str | None,
             drive_id: str | None, force: bool) -> dict:
    """An exported .docx as a Google Doc, replaced in place like any other
    upload. `pages` with their `doc_build` (`export.export_published`)
    give it a tab each. With one page or none Google's own import is the
    Doc, which keeps everything a .docx can carry; its one tab takes the
    page's title."""
    path = Path(path)
    known = drive_id or stored_doc(db, manuscript, path.name)
    notes: list[str] = []
    if known:
        note = _guard_readers(service, known, docs_service, force)
        notes += [note] if note else []
    if not pages or len(pages) < 2:
        up = upload_export(db, manuscript, path, service, as_doc=True,
                           drive_id=drive_id)
        tabs: list[tuple[int, str]] = []
        if pages:
            from . import doc_tabs
            tab = doc_tabs.flat_tabs(_execute(docs_service.documents().get(
                documentId=up["file_id"], includeTabsContent=True)))[0]
            _execute(docs_service.documents().batchUpdate(
                documentId=up["file_id"], body={"requests": [
                    {"updateDocumentTabProperties": {
                        "tabProperties": {"tabId": tab["id"],
                                          "title": pages[0].title},
                        "fields": "title"}}]}))
            tabs = [(0, pages[0].title)]
        return {**up, "tabs": tabs, "notes": notes}
    return _upload_tabs(db, manuscript, path, service, docs_service, pages,
                        doc_build, (watermark or "").strip(), drive_id, notes)


def _upload_tabs(db: Database, manuscript: dict, path: Path, service,
                 docs_service, pages: list[DocPage], doc_build: str,
                 watermark: str, drive_id: str | None,
                 notes: list[str]) -> dict:
    from googleapiclient.http import MediaFileUpload

    from . import doc_tabs

    key = f"{path.name} (Google Doc)"
    meta = _mapping(db, manuscript)
    entry = meta.setdefault("gdocs", {}).setdefault(
        UPLOADS_KEY, {}).setdefault(key, {})
    if drive_id and drive_id != entry.get("file_id"):
        entry.update(file_id=drive_id, tabs={})
    # The throwaway import lives until its pictures have been copied.
    temp = _execute(service.files().create(
        body={"name": f"authorlm-temp-{path.stem}"[:100], "mimeType": GDOC_MIME},
        media_body=MediaFileUpload(str(doc_build), mimetype=DOCX_MIME,
                                   resumable=False), fields="id"))["id"]
    try:
        imported = _execute(docs_service.documents().get(
            documentId=temp, includeTabsContent=True))
        created = False
        if entry.get("file_id"):
            try:
                gone = _execute(service.files().get(
                    fileId=entry["file_id"], fields="trashed")).get("trashed")
            except Exception as err:
                if not _doc_gone(err):
                    raise
                gone = True
            if gone:
                entry.update(file_id=None, tabs={})
        if not entry.get("file_id"):
            # Readers see this name, so it has no file names in it.
            book = (load_settings(manuscript)["title"].strip()
                    or manuscript["name"])
            entry["file_id"] = _new_doc(
                manuscript, meta, service,
                f"{book} - {watermark}" if watermark else book, watermark)
            entry["tabs"], created = {}, True
        entry["as_doc"] = True
        # Remembered before it is filled: a run that stops half way is
        # finished by the next one, in the same Doc.
        _save_mapping(db, manuscript, meta)
        written = doc_tabs.write_doc(docs_service, entry["file_id"], imported,
                                     pages, watermark, entry.get("tabs") or {})
    finally:
        _execute(service.files().delete(fileId=temp))
    entry["tabs"] = written.tab_ids
    _save_mapping(db, manuscript, meta)
    notes += [f"not kept in the Doc: {n} × {what}"
              for what, n in written.lost.items()]
    how = ("a new Doc from a template with a tab for every file has them "
           "('authorlm export doc-template' makes one or counts its tabs)")
    for what, titles in (("page number", written.no_number),
                         ("diagonal watermark", written.no_diagonal)):
        if titles:
            notes.append(f"no {what} on {len(titles)} of {len(written.tabs)} "
                         f"tabs ({', '.join(titles)}): Google's API cannot add "
                         f"one; {how}")
    return {"file_id": entry["file_id"], "url": _doc_url(entry["file_id"]),
            "created": created, "name": key, "tabs": list(written.tabs),
            "notes": notes}


def _new_doc(manuscript: dict, meta: dict, service, name: str,
             watermark: str) -> str:
    """A Doc to write tabs into: a copy of the template when its page
    marks are wanted, else a blank one."""
    parents = [_ensure_folder(manuscript, meta, service)]
    template = load_settings(manuscript)["doc_template"].strip()
    if not (watermark and template):
        return _execute(service.files().create(
            body={"name": name, "mimeType": GDOC_MIME, "parents": parents},
            fields="id"))["id"]
    try:
        return _execute(service.files().copy(
            fileId=parse_doc_id(template), fields="id",
            body={"name": name, "parents": parents}))["id"]
    except Exception as err:
        if not _doc_gone(err):
            raise
        raise ValueError(
            f"the template Doc {template} is not on Drive any more: "
            "'authorlm export set doc_template \"\"' forgets it, "
            "'authorlm export doc-template' makes a new one") from err


def doc_template(manuscript: dict, db: Database, service, docs_service,
                 workdir: Path) -> dict:
    """The manuscript's template Doc: made (one blank tab with both page
    marks) and remembered in the export settings when there is none, else
    counted. Its tabs are duplicated by hand: no API request does that."""
    from googleapiclient.http import MediaFileUpload

    from . import doc_tabs

    stored = load_settings(manuscript)["doc_template"].strip()
    created = not stored
    if created:
        path = workdir / "template.docx"
        doc_tabs.build_template(path)
        meta = _mapping(db, manuscript)
        stored = _execute(service.files().create(
            body={"name": "AuthorLM export template", "mimeType": GDOC_MIME,
                  "parents": [_ensure_folder(manuscript, meta, service)]},
            media_body=MediaFileUpload(str(path), mimetype=DOCX_MIME,
                                       resumable=False), fields="id"))["id"]
        _save_mapping(db, manuscript, meta)
        set_setting(manuscript, "doc_template", stored)
    doc_id = parse_doc_id(stored)
    tabs = doc_tabs.template_tabs(_execute(docs_service.documents().get(
        documentId=doc_id, includeTabsContent=True)))
    return {"url": _doc_url(doc_id), "created": created, "tabs": tabs}
