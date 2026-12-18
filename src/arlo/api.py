"""
The query service API, the test UI and the admin page.

    GET  /                       Ask Arlo: one question, the answer and its sources (search-page style)
    GET  /ask                    the same page (older links)
    GET  /admin                  admin page
    POST /api/ask                {question, version?, mode?} -> answer, sources, version, timeline
    POST /api/ask/stream         same, as server-sent events (context, delta..., final)
    GET  /api/document?id=...    one document (doc ID, URL or file name) with its text
    GET  /api/documents?q=...    find documents by title / URL
    GET  /api/features?name=...  feature timeline entries
    GET  /api/versions           versions with loaded documentation
    GET  /api/data               the data sets loaded: documents, chunks, last refreshed
    GET  /api/tools              live sources (MCP tools) asked at question time: Jira, ...
    GET  /api/docs               the API's interactive documentation (Swagger UI)
    POST /mcp                    MCP (streamable HTTP, stateless): Arlo's MCP tools for Claude Code,
                                 without a local `arlo mcp` process (mcp_server.http_app)

    /api/admin/...               status, sources, sync, runs, changes, review queue

v1: no login. Network access (laptop, VPN) is the access control; admin
authorization comes with single sign-on (see README). On the platform's Container
Manager, the platform authenticates every caller before a request reaches Arlo.

Pages and their scripts use relative paths: on the platform the service is served
under a path prefix (/_service/uds/_db/arlo/arlo/), forwarded to Arlo's root.

With ARLO_SYNC_SCHEDULE set (the image: Saturday 08:00 UTC (midnight Pacific)) the service also runs
the weekly sync (scheduler.py).
"""
from __future__ import annotations

import json
import threading
import traceback
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote

from arango_ai_sdk.exceptions import DatabaseNotFoundError
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import review
from .corpus import Corpus
from .documents import now_iso
from . import mcp_server
from .query import get_service
from .registry import load_registry
from .settings import get_settings
from .store import DatabaseMissing, get_db, recent
from .timeline import feature_history

WEB = Path(__file__).parent / "web"
# Pages are revalidated on every load, so a redeploy shows at once (no stale page from the browser cache).
NO_CACHE = {"Cache-Control": "no-cache"}

# servers ".." : the API docs page (…/api/docs) sends its "Try it out" calls to Arlo's root, also under the
# platform's path prefix (/_service/uds/_db/arlo/arlo/), where an absolute "/" would leave Arlo.
# MCP over HTTP at /mcp (mcp_server.http_app). Added so Claude Code can connect to Arlo directly,
# with no `arlo mcp` process on the laptop (~60 MB per open Claude Code session).
_mcp_http = mcp_server.http_app()


@asynccontextmanager
async def _lifespan(_app):
    """Startup and shutdown. A lifespan replaces the former @app.on_event("startup") handler,
    because the MCP endpoint needs its session manager running for the app's whole life (an
    async context, which a startup event cannot hold open), and FastAPI ignores on_event
    handlers once an app has a lifespan: the scheduler start had to move in here with it."""
    _start_scheduler()
    async with mcp_server.mcp.session_manager.run():
        yield


app = FastAPI(title="Arlo", version="1.0.0", docs_url=None, redoc_url=None, openapi_url="/api/openapi.json",
              servers=[{"url": "..", "description": "this Arlo"}], lifespan=_lifespan)
app.mount("/static", StaticFiles(directory=WEB), name="static")
_openapi = app.openapi


def _openapi_with_mcp():
    """The OpenAPI document, plus /mcp: a plain route (not FastAPI's), so FastAPI does not list it itself."""
    if app.openapi_schema:
        return app.openapi_schema
    schema = _openapi()
    schema["paths"]["/mcp"] = {"post": {
        "tags": ["MCP"], "summary": "MCP (streamable HTTP, stateless)", "operationId": "mcp",
        "description": "Arlo's MCP tools over MCP's streamable HTTP transport, for Claude Code and other MCP clients: "
                       "search_arango_docs, get_document, find_documents, feature_history, list_versions. "
                       "One JSON-RPC 2.0 request per POST, one JSON answer (no session). Send "
                       "`Accept: application/json, text/event-stream`. On the platform, send a platform JWT "
                       "(`Authorization: bearer <jwt>`); the MCP page (../mcp-setup) has the setup and an auth helper.",
        "requestBody": {"required": True, "content": {"application/json": {
            "schema": {"type": "object", "required": ["jsonrpc", "method"], "properties": {
                "jsonrpc": {"type": "string", "enum": ["2.0"]}, "id": {"type": ["integer", "string"]},
                "method": {"type": "string"}, "params": {"type": "object"}}},
            "example": {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                "name": "search_arango_docs", "arguments": {"question": "What is the status of Jira issue BTS-2609?"}}}}}},
        "responses": {"200": {"description": "JSON-RPC 2.0 response", "content": {"application/json": {}}}},
    }}
    return schema


app.openapi = _openapi_with_mcp
# The SDK's /mcp route, added to Arlo's own routes. Not app.mount("/mcp", ...): a mount answers a
# POST to /mcp (no trailing slash) with a redirect to /mcp/, which MCP clients do not follow.
app.router.routes.extend(_mcp_http.routes)


def _start_scheduler() -> None:
    from .scheduler import start_scheduler

    def log(message: str) -> None:
        print(message, flush=True)

    def refreshed() -> None:
        get_service().clear_cache()  # new categories and versions are visible right away

    def start() -> None:
        settings = get_settings()
        # A fresh container has no local corpus: restore it from the database first, so
        # answers get the documentation's version markers and the earlier-docs check
        # (QueryService.earlier_docs). Before the scheduler, so a sync never runs alongside.
        if settings.corpus_in_db and not (settings.corpus_dir / "manifest.json").is_file():
            try:
                from .state import restore_corpus

                restore_corpus(get_db(settings, create=False), settings, log)
                get_service().clear_cache()
            except Exception as exc:  # noqa: BLE001 - answering works without it
                log(f"corpus restore skipped: {exc}")
        start_scheduler(settings.sync_schedule, log, on_finish=refreshed)

    threading.Thread(target=start, name="arlo-startup", daemon=True).start()


class Question(BaseModel):
    question: str
    version: str | None = None
    mode: str | None = None  # local | unified | global; default: ARLO_QUERY_MODE (local)
    style: str = ""


@app.exception_handler(DatabaseMissing)
@app.exception_handler(DatabaseNotFoundError)
def _not_loaded(_request, _exc: Exception):
    return JSONResponse({"error": "Nothing is loaded yet: run `arlo load` (or Sync now on the admin page)."}, status_code=503)


@app.exception_handler(Exception)
def _errors(_request, exc: Exception):
    status = 400 if isinstance(exc, (ValueError, review.ReviewError)) else 500
    return JSONResponse({"error": f"{type(exc).__name__}: {exc}"}, status_code=status)


# ---------------------------------------------------------------------------- pages
@app.get("/", include_in_schema=False)
@app.get("/ask", include_in_schema=False)
def page_ask():
    return FileResponse(WEB / "ask.html", headers=NO_CACHE)


@app.get("/admin", include_in_schema=False)
def page_admin():
    return FileResponse(WEB / "admin.html", headers=NO_CACHE)


@app.get("/mcp-setup", include_in_schema=False)
def page_mcp_setup():
    return FileResponse(WEB / "mcp.html", headers=NO_CACHE)


@app.get("/about", include_in_schema=False)
def page_about():
    return FileResponse(WEB / "about.html", headers=NO_CACHE)


@app.get("/doc/{key}", include_in_schema=False)
def page_document(key: str):
    """One document, readable: the citation link for documents without a public URL (internal ones)."""
    doc = get_service().get_document(key)
    if not doc:
        raise HTTPException(404, "No such document")
    import html

    title = html.escape(doc.get("title") or "Document")
    text = json.dumps(doc.get("text", "")).replace("</", "<\\/")
    page = f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>{title}</title>
<link rel="stylesheet" href="../static/style.css">
<script src="https://cdn.jsdelivr.net/npm/marked@12.0.2/marked.min.js"></script>
<script src="https://cdn.jsdelivr.net/npm/dompurify@3.1.6/dist/purify.min.js"></script></head>
<body><header class="top"><h1>Arlo <span>document</span></h1><nav data-arlo-nav></nav></header>
<script src="../static/nav.js"></script>
<main><div class="panel" id="doc"></div></main>
<script>const t = {text}; const el = document.getElementById("doc");
if (window.marked && window.DOMPurify) el.innerHTML = DOMPurify.sanitize(marked.parse(t));
else {{ const pre = document.createElement("pre"); pre.textContent = t; el.appendChild(pre); }}</script></body></html>"""
    from fastapi.responses import HTMLResponse

    return HTMLResponse(page)


@app.get("/api/docs", include_in_schema=False)
def page_api_docs():
    """Swagger UI, loading the schema by a relative URL (FastAPI's own page asks for /api/openapi.json, which
    under the platform's path prefix is outside Arlo: "Failed to load API definition")."""
    from fastapi.openapi.docs import get_swagger_ui_html

    page = get_swagger_ui_html(openapi_url="openapi.json", title="Arlo API").body.decode()
    # Arlo's top-right links, floated over Swagger UI (the OpenAPI document itself is untouched).
    page = page.replace("</head>", '<link rel="stylesheet" href="../static/style.css"><style>body{background:#fff;color:#3b4151}'
                        ':root{--panel:#fff;--border:#dde2e8;--muted:#5f6b7a;--text:#1d2330}'
                        '.swagger-ui .information-container{padding-top:24px}</style></head>', 1)
    page = page.replace("</body>", '<script src="../static/nav.js"></script></body>', 1)
    from fastapi.responses import HTMLResponse

    return HTMLResponse(page)


def _db_or_none(settings):
    try:
        return get_db(settings, create=False)
    except BaseException:  # noqa: BLE001 - the registry file still answers
        return None


# ---------------------------------------------------------------------------- query
@app.get("/api/health")
def health():
    settings = get_settings()
    info = {"database": settings.db_name, "project": settings.project, "time": now_iso()}
    try:
        get_db(settings, create=False)
        info["database_ok"] = True
    except BaseException as exc:  # noqa: BLE001 - report, don't crash
        info["database_ok"] = False
        info["error"] = str(exc)
    return info


@app.post("/api/ask")
def ask(q: Question):
    return get_service().ask(q.question, q.version, q.mode, q.style)


@app.post("/api/ask/stream")
def ask_stream(q: Question):
    service = get_service()

    def events():
        try:
            for event in service.ask_stream(q.question, q.version, q.mode, q.style):
                yield f"data: {json.dumps(event, default=str)}\n\n"
        except Exception as exc:  # report in the stream; the HTTP status is already sent
            yield f"data: {json.dumps({'type': 'error', 'text': f'{type(exc).__name__}: {exc}'})}\n\n"

    return StreamingResponse(events(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})


@app.get("/api/document")
def document(id: str):
    doc = get_service().get_document(id)
    if not doc:
        raise HTTPException(404, "No such document")
    return doc


@app.get("/api/documents")
def documents(q: str, version: str | None = None, limit: int = 20):
    return get_service().find_documents(q, version, limit)


@app.get("/api/features")
def features(name: str):
    return feature_history(get_db(create=False), name)


@app.get("/api/versions")
def versions():
    vm = get_service().version_map()
    return {"latest": vm["latest"], "versions": sorted(vm["versions"]), "categories": vm["categories"]}


@app.get("/api/data")
def data_loaded():
    """Per data set (category) with documents: its name, documents, chunks and when it last changed."""
    settings = get_settings()
    categories = load_registry(settings.sources_file).categories
    try:
        db = get_db(settings, create=False)
    except DatabaseMissing:
        return {"datasets": [], "last_checked": None}
    docs = {r["category"]: r for r in db.aql.execute(
        "FOR d IN arlo_documents COLLECT category = d.category AGGREGATE n = COUNT(1), refreshed = MAX(d.updated_at) "
        "RETURN {category, n, refreshed}"
    )}
    chunks = {}
    if db.has_collection(f"{settings.project}_Chunks"):
        prefix = settings.project + "_"
        for r in db.aql.execute(
            "FOR c IN @@chunks COLLECT p = c.partition_id WITH COUNT INTO n RETURN {p, n}",
            bind_vars={"@chunks": f"{settings.project}_Chunks"},
        ):
            # partition IDs are <project>_<category>_<number>_<letter>
            name = (r["p"] or "").removeprefix(prefix).rsplit("_", 2)[0]
            chunks[name] = chunks.get(name, 0) + r["n"]
    checked = next(db.aql.execute(
        "FOR r IN arlo_sync_runs FILTER r.status == 'ok' SORT r.finished_at DESC LIMIT 1 RETURN r.finished_at"
    ), None)
    order = list(categories)
    rows = [
        {
            "category": name,
            "name": (categories[name].label or categories[name].description or name) if name in categories else name,
            "documents": d["n"],
            "chunks": chunks.get(name, 0),
            "refreshed": d["refreshed"],
        }
        for name, d in docs.items()
    ]
    rows.sort(key=lambda r: order.index(r["category"]) if r["category"] in order else len(order))
    return {"datasets": rows, "last_checked": checked}


@app.get("/api/tools")
def live_tools():
    """The live sources (registry type mcp): systems asked at question time instead of loaded (Jira, ...)."""
    from .live import describe

    settings = get_settings()
    registry = load_registry(settings.sources_file, _db_or_none(settings))
    return {"tools": [describe(s) for s in registry.sources if s.type == "mcp" and s.enabled]}


# ---------------------------------------------------------------------------- admin: status
@app.get("/api/admin/status")
def admin_status():
    settings = get_settings()
    corpus = Corpus(settings.corpus_dir)
    try:
        db = get_db(settings, create=False)  # looking never creates anything on the server
    except DatabaseMissing:
        return {
            "corpus": corpus.stats(), "loaded": [], "timeline": {"features": 0, "events": 0},
            "retriever": f"nothing loaded yet: database {settings.db_name!r} is created by the first load",
            "pending_reviews": 0, "sync": _sync_state(),
        }
    loaded = list(db.aql.execute(
        "FOR d IN arlo_documents COLLECT category = d.category, status = d.status WITH COUNT INTO n RETURN {category, status, n}"
    ))
    timeline = {
        "features": db.collection("arlo_features").count(),
        "events": db.collection("arlo_feature_events").count(),
    }
    retriever = None
    try:
        retriever = get_service().platform.retriever().service_id
    except Exception as exc:  # noqa: BLE001
        retriever = f"not available: {exc}"
    return {
        "corpus": corpus.stats(),
        "loaded": loaded,
        "timeline": timeline,
        "retriever": retriever,
        "pending_reviews": db.collection("arlo_review").find({"status": "pending"}).count(),
        "sync": _sync_state(),
    }


def _source_links(source, settings, docs: dict | None = None) -> list[dict]:
    """
    What a source points at, for the admin page: [{kind, label, url, note?, pages?, internal?}].
    kind: repo | site | page | space | link | search | file | folder. docs: this source's documents
    in the corpus ({doc_id: metadata}), for page counts and titles.
    """
    from .connectors import CONNECTORS

    opt, links, docs = source.options, [], docs or {}

    def add(kind, url, label="", **more):
        if url and str(url).startswith(("http://", "https://")):
            links.append({"kind": kind, "url": str(url), "label": str(label or url),
                          **{k: v for k, v in more.items() if v not in (None, "")}})

    base = settings.atlassian_base_url
    wiki = f"{base}/wiki" if base else ""
    if source.type == "git":
        add("repo", str(opt.get("repo", "")).removesuffix(".git"), "Repository")
        add("site", opt.get("base_url"), "Published at")
    elif source.type == "web":
        for url in opt.get("urls") or []:
            add("page", url)
        add("site", opt.get("sitemap"), "Sitemap")
    elif source.type == "links":
        titles = {m.get("url"): m.get("title") for m in docs.values()}
        for entry in CONNECTORS["links"](source, settings, {}, docs).entries():
            add("link", entry["url"], entry.get("title") or titles.get(entry["url"]), note=entry.get("note"),
                internal=bool(entry.get("internal", source.internal)))
    elif source.type == "confluence":
        titles = {d.split(":", 1)[1]: m.get("title") for d, m in docs.items()}
        entries = CONNECTORS["confluence"](source, settings, {}, docs).entries()
        picked = {e["id"] for e in entries if e["kind"] == "page"}
        by_entry: dict[str, int] = {}
        for m in docs.values():
            tag = (m.get("extra") or {}).get("_entry")
            if tag:
                by_entry[tag] = by_entry.get(tag, 0) + 1
        for entry in entries:
            if entry["kind"] == "space":
                key = entry["key"]
                # Pages of the space that came through it (not the ones picked on their own).
                pages = sum(1 for d, m in docs.items() if f"/spaces/{key}/" in str(m.get("url", ""))
                            and d.split(":", 1)[1] not in picked)
                filtered = bool(entry.get("title_match") or entry.get("modified_within_days"))
                label = entry.get("title") if entry.get("approved") and entry.get("title") else f"Space {key}"
                add("space", f"{wiki}/spaces/{quote(key)}" if wiki else entry.get("url", ""), label,
                    note=entry.get("note"), pages=pages, scope="filtered pages" if filtered else "all pages",
                    approved=bool(entry.get("approved")))
            else:
                url = entry.get("url") or (f"{wiki}/pages/viewpage.action?pageId={quote(entry['id'])}" if wiki else "")
                children = bool(entry.get("include_children"))
                add("page", url, entry.get("title") or titles.get(entry["id"]) or f"Page {entry['id']}",
                    note=entry.get("note"), children=children, approved=bool(entry.get("approved")),
                    pages=by_entry.get(f"page:{entry['id']}") if children else None)
    elif source.type == "jira" and base and opt.get("jql"):
        add("search", f"{base}/issues/?jql={quote(str(opt['jql']))}", "Issues (JQL)")
    elif source.type == "gdrive":
        for fid in opt.get("files") or []:
            add("file", f"https://drive.google.com/file/d/{quote(str(fid))}/view", f"File {fid}")
        for fid in opt.get("folders") or []:
            add("folder", f"https://drive.google.com/drive/folders/{quote(str(fid))}", f"Folder {fid}")
    return links


@app.get("/api/admin/sources")
def admin_sources():
    settings = get_settings()
    from .live import describe

    registry = load_registry(settings.sources_file, _db_or_none(settings))
    corpus = Corpus(settings.corpus_dir)
    stats = corpus.stats()["by_source"]
    return [
        {**s.as_dict(), "documents": stats.get(s.name, 0), "last_sync": corpus.cursor(s.name).get("last_sync"),
         "links": _source_links(s, settings, corpus.documents_of(s.name)),
         **({"live": describe(s)} if s.type == "mcp" else {})}
        for s in registry.sources
    ]


class Enabled(BaseModel):
    enabled: bool


@app.post("/api/admin/sources/{name}/enabled")
def admin_source_enabled(name: str, body: Enabled):
    settings = get_settings()
    db = _db_or_none(settings)
    registry = load_registry(settings.sources_file, db)
    try:
        registry.set_enabled(name, body.enabled, db)  # kept in the database: survives a redeploy
    except KeyError as exc:
        raise HTTPException(404, str(exc)) from exc
    get_service().clear_cache()  # live sources switched on or off answer at once
    return {"name": name, "enabled": body.enabled, "saved_in_database": db is not None}


@app.get("/api/admin/runs")
def admin_runs(limit: int = 20):
    try:
        return recent(get_db(create=False), "arlo_sync_runs", "started_at", limit)
    except DatabaseMissing:
        return []


@app.get("/api/admin/changes")
def admin_changes(limit: int = 100):
    try:
        return recent(get_db(create=False), "arlo_changes", "at", limit)
    except DatabaseMissing:
        return []


# ---------------------------------------------------------------------------- admin: sync now
_sync = {"thread": None, "log": [], "run": None, "started_at": None, "error": None}
_sync_lock = threading.Lock()


def _sync_state() -> dict:
    thread = _sync["thread"]
    return {
        "running": bool(thread and thread.is_alive()),
        "started_at": _sync["started_at"],
        "log": _sync["log"][-300:],
        "status": (_sync["run"] or {}).get("status"),
        "error": _sync["error"],
        "schedule": _schedule_state(),
    }


def _schedule_state() -> dict | None:
    from .scheduler import current

    scheduler = current()
    return scheduler.status() if scheduler else None


class SyncRequest(BaseModel):
    source: str | None = None
    full: bool = False
    load: bool = True


@app.post("/api/admin/sync")
def admin_sync(body: SyncRequest):
    from .sync import run_sync

    with _sync_lock:
        if _sync["thread"] and _sync["thread"].is_alive():
            raise HTTPException(409, "A sync is already running")
        _sync.update(log=[], run=None, started_at=now_iso(), error=None)

        def work():
            try:
                _sync["run"] = run_sync(
                    sources=[body.source] if body.source else None, full=body.full, load=body.load,
                    trigger="admin", log=_sync["log"].append,
                )
            except BaseException as exc:  # noqa: BLE001 - shown on the admin page
                _sync["error"] = f"{type(exc).__name__}: {exc}"
                _sync["log"].append(traceback.format_exc(limit=3))
            finally:
                get_service().clear_cache()  # new categories and versions are visible right away

        _sync["thread"] = threading.Thread(target=work, name="arlo-sync", daemon=True)
        _sync["thread"].start()
    return _sync_state()


@app.get("/api/admin/sync")
def admin_sync_state():
    return _sync_state()


# ---------------------------------------------------------------------------- admin: review queue
class UrlSubmission(BaseModel):
    url: str
    category: str = "internal"
    version: str = ""
    note: str = ""
    submitted_by: str = ""
    include_children: bool = False  # a Confluence page with every page below it


@app.get("/api/admin/review")
def admin_review(status: str | None = "pending"):
    return review.list_items(None if status == "all" else status)


@app.post("/api/admin/review/url")
def admin_review_url(body: UrlSubmission):
    try:
        return review.submit_url(body.url, body.submitted_by, body.category, body.version, body.note,
                                 include_children=body.include_children)
    except review.ReviewError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/admin/review/upload")
async def admin_review_upload(
    file: UploadFile = File(...),
    category: str = Form("internal"),
    version: str = Form(""),
    title: str = Form(""),
    replaces: str = Form(""),
    note: str = Form(""),
    submitted_by: str = Form(""),
):
    content = await file.read()
    if len(content) > 50 * 1024 * 1024:
        raise HTTPException(413, "Files up to 50 MB")
    import anyio

    return await anyio.to_thread.run_sync(
        lambda: review.submit_file(file.filename or "upload", content, submitted_by, category, version, title, replaces, note)
    )


@app.post("/api/admin/review/{key}/approve")
def admin_review_approve(key: str):
    return review.approve(key)


class Rejection(BaseModel):
    reason: str = ""


@app.post("/api/admin/review/{key}/reject")
def admin_review_reject(key: str, body: Rejection):
    review.reject(key, body.reason)
    return {"rejected": key}


@app.get("/api/admin/uploads")
def admin_uploads():
    """Uploaded documents that a new upload can replace."""
    corpus = Corpus(get_settings().corpus_dir)
    return [
        {"doc_id": d, "title": m.get("title"), "last_modified": m.get("last_modified")}
        for d, m in sorted(corpus.documents.items(), key=lambda kv: kv[1].get("title", ""))
        if d.startswith("upload:")
    ]


@app.get("/api/admin/categories")
def admin_categories():
    registry = load_registry(get_settings().sources_file)
    return [{"name": c.name, "strategy": c.strategy, "description": c.description} for c in registry.categories.values()]
