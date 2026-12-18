"""
The review queue (Part 1.3): documents added from the admin page wait here
until a curator approves them. Nothing is loaded without approval.

  URL      fetched straight away (with the configured credentials for GitHub,
           Jira, Confluence or Drive) so the curator sees a preview; on
           approval it joins the source that loads its kind: a Confluence page
           the confluence source, any other URL the links source (curated-links).
           Either re-fetches it on every sync
  upload   kept in data/uploads/ until approved; then moved into the drop folder
           with a sidecar giving it a stable ID. An upload can replace an
           earlier upload: it then keeps that upload's ID, so the old version's
           chunks and graph links are replaced, not duplicated

Every new item is compared with the corpus: a near-duplicate of a document
from a different source is flagged for the curator instead of being loaded twice.
"""
from __future__ import annotations

import json
import shutil
import uuid
from pathlib import Path

from .corpus import Corpus
from .documents import file_name_for, file_to_markdown, now_iso, sketch, sketch_similarity, slugify
from .fetchers import confluence_page_id, confluence_space_key, fetch_url
from .settings import Settings, get_settings
from .store import DatabaseMissing, get_db

DUPLICATE_THRESHOLD = 0.8

# The approved links, in the database (arlo_categories, key "curated_links"): the service's disk is
# scratch, wiped on every redeploy or restart, so a file alone loses them (and the next sync would
# then drop their documents as deleted). The file data/curated_links.json is kept as a copy and is
# what a setup without the database reads.
LINKS_KEY = "curated_links"


def _links_db(settings: Settings):
    try:
        return get_db(settings, create=False)
    except Exception:  # noqa: BLE001 - no database (or no platform settings): the file answers
        return None


def curated_links(settings: Settings | None = None, path: Path | None = None) -> list[dict]:
    """The approved links: the database copy, else the file."""
    settings = settings or get_settings()
    path = Path(path or settings.curated_links_file)
    db = _links_db(settings)
    if db is not None:
        doc = db.collection("arlo_categories").get(LINKS_KEY)
        if doc is not None:
            return list(doc.get("links") or [])
    try:
        return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else []
    except (OSError, ValueError):
        return []


def links_for(source, settings: Settings | None = None) -> list[dict]:
    """
    The approved links a source fetches: those approved into it ("source"). A link from before
    sources were split by kind has none and belongs to the links source.
    """
    settings = settings or get_settings()
    mine = []
    for link in curated_links(settings, source.options.get("file")):
        owner = link.get("source")
        if owner == source.name or (not owner and source.type == "links"):
            mine.append(link)
    return mine


def target_source(url: str, settings: Settings) -> str:
    """The source an approved URL joins: an enabled confluence source for a Confluence page, else the links source."""
    from .registry import load_registry

    registry = load_registry(settings.sources_file, _links_db(settings))
    wanted = "confluence" if confluence_page_id(url, settings) or confluence_space_key(url, settings) else "links"
    for kind in (wanted, "links"):
        for source in registry.sources:
            if source.type == kind and source.enabled:
                return source.name
    return "curated-links"


def save_curated_links(links: list[dict], settings: Settings | None = None, path: Path | None = None) -> None:
    settings = settings or get_settings()
    path = Path(path or settings.curated_links_file)
    db = _links_db(settings)
    if db is not None:
        db.collection("arlo_categories").insert({"_key": LINKS_KEY, "kind": "curated_links", "links": links,
                                                 "saved_at": now_iso()}, overwrite=True)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(links, indent=1), encoding="utf-8")
    except OSError:
        if db is None:
            raise


class ReviewError(ValueError):
    pass


def _sketch_cache(settings: Settings) -> Path:
    return settings.corpus_dir / ".sketches.json"


def near_duplicates(settings: Settings, text: str, exclude_source: str = "", exclude_doc: str = "", limit: int = 3) -> list[dict]:
    """Corpus documents whose text is nearly the same as `text` (estimated Jaccard >= threshold)."""
    corpus = Corpus(settings.corpus_dir)
    cache_path = _sketch_cache(settings)
    cache = json.loads(cache_path.read_text()) if cache_path.is_file() else {}
    target = sketch(text)
    hits, dirty = [], False
    for doc_id, meta in corpus.documents.items():
        if doc_id == exclude_doc or (exclude_source and meta.get("source") == exclude_source):
            continue
        sig = cache.get(meta["hash"])
        if sig is None:
            path = corpus.path_for(meta)
            if not path.is_file():
                continue
            sig = sketch(path.read_text(encoding="utf-8"))
            cache[meta["hash"]] = sig
            dirty = True
        score = sketch_similarity(target, sig)
        if score >= DUPLICATE_THRESHOLD:
            hits.append({"doc_id": doc_id, "title": meta.get("title"), "url": meta.get("url"),
                         "source": meta.get("source"), "similarity": round(score, 3)})
    if dirty:
        live = {m["hash"] for m in corpus.documents.values()}
        cache_path.write_text(json.dumps({h: s for h, s in cache.items() if h in live}))
    return sorted(hits, key=lambda h: -h["similarity"])[:limit]


def _confluence_listing(url: str, include_children: bool, settings: Settings) -> dict | None:
    """
    A Confluence space URL, or a page URL with its child pages: what it takes in, for the review queue.
    {scope: space|tree, space|page_id, pages, titles, title, url, native_id, preview, chars}. None: a single page or another URL.
    """
    key = confluence_space_key(url, settings)
    page_id = confluence_page_id(url, settings)
    if not key and not (page_id and include_children):
        if include_children:
            raise ReviewError("\"Include child pages\" works for Confluence pages and spaces only.")
        return None
    from .connectors.atlassian import AtlassianClient

    client = AtlassianClient(settings)
    if key:
        space = client.confluence_space(key)
        key = space.get("key", key)
        pages = client.confluence_space_pages(key)
        info = {"scope": "space", "space": key, "title": f"Confluence space {key}: {space.get('name', '')}".rstrip(": "),
                "url": f"{client.base}/wiki/spaces/{key}", "native_id": f"confluence-space:{key}"}
        head = ""
    else:
        page = client.confluence_page(page_id)
        title, body = client.confluence_page_markdown(page)
        pages = [page, *client.confluence_descendants(page_id)]
        info = {"scope": "tree", "page_id": str(page_id), "title": f"{title} (and its child pages)",
                "url": client.confluence_url(page), "native_id": f"confluence:{page_id}"}
        head = body[:2000] + "\n\n"
    titles = [p.get("title", "") for p in pages]
    shown = "\n".join(f"- {t}" for t in titles[:60]) + (f"\n- ... and {len(titles) - 60} more" if len(titles) > 60 else "")
    info.update(pages=len(pages), preview=f"{head}{len(pages)} page{'s' if len(pages) != 1 else ''}:\n{shown}", chars=0)
    return info


def submit_url(url: str, submitted_by: str = "", category: str = "internal", version: str = "", note: str = "",
               settings: Settings | None = None, include_children: bool = False) -> dict:
    settings = settings or get_settings()
    listing = _confluence_listing(url, include_children, settings)
    if listing:
        item = {
            "_key": uuid.uuid4().hex[:16],
            "kind": "url",
            "url": listing["url"],
            "native_id": listing["native_id"],
            "title": listing["title"],
            "preview": listing["preview"],
            "chars": 0,
            "confluence": {k: listing[k] for k in ("scope", "space", "page_id", "pages") if k in listing},
            "category": category,
            "version": version,
            "note": note,
            "submitted_by": submitted_by,
            "submitted_at": now_iso(),
            "status": "pending",
            "duplicates": [],
        }
        if listing["scope"] == "space":
            have = [m for m in Corpus(settings.corpus_dir).documents.values()
                    if f"/spaces/{listing['space']}/" in str(m.get("url", ""))]
            if have:
                item["already_in_arlo"] = {"doc_id": listing["native_id"],
                                           "source": f"{have[0].get('source')} ({len(have)} pages of this space)"}
        get_db(settings).collection("arlo_review").insert(item)
        return item
    fetched = fetch_url(url, settings)
    if not fetched.body.strip():
        raise ReviewError("The page has no text content.")
    item = {
        "_key": uuid.uuid4().hex[:16],
        "kind": "url",
        "url": fetched.url or url,
        "native_id": fetched.native_id,
        "title": fetched.title,
        "preview": fetched.body[:4000],
        "chars": len(fetched.body),
        "last_modified": fetched.last_modified,
        "category": category,
        "version": version,
        "note": note,
        "submitted_by": submitted_by,
        "submitted_at": now_iso(),
        "status": "pending",
        "duplicates": near_duplicates(settings, fetched.body, exclude_source="curated-links", exclude_doc=fetched.native_id),
    }
    existing = Corpus(settings.corpus_dir).documents.get(fetched.native_id)
    if existing:
        item["already_in_arlo"] = {"doc_id": fetched.native_id, "source": existing.get("source")}
    get_db(settings).collection("arlo_review").insert(item)
    return item


def submit_file(filename: str, content: bytes, submitted_by: str = "", category: str = "internal", version: str = "",
                title: str = "", replaces: str = "", note: str = "", settings: Settings | None = None) -> dict:
    settings = settings or get_settings()
    safe_name = Path(filename).name
    if not safe_name or not content:
        raise ReviewError("Empty upload.")
    key = uuid.uuid4().hex[:16]
    folder = settings.uploads_dir / key
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / safe_name
    path.write_bytes(content)
    try:
        detected_title, body = file_to_markdown(path)
    except Exception as exc:
        shutil.rmtree(folder, ignore_errors=True)
        raise ReviewError(f"Cannot read {safe_name}: {exc}") from exc
    if replaces:
        corpus = Corpus(settings.corpus_dir)
        if replaces not in corpus.documents or not replaces.startswith("upload:"):
            shutil.rmtree(folder, ignore_errors=True)
            raise ReviewError(f"{replaces!r} is not an uploaded document that can be replaced.")
    item = {
        "_key": key,
        "kind": "upload",
        "file": str(path.relative_to(settings.data_dir)),
        "filename": safe_name,
        "title": title or detected_title,
        "preview": body[:4000],
        "chars": len(body),
        "category": category,
        "version": version,
        "replaces": replaces,
        "note": note,
        "submitted_by": submitted_by,
        "submitted_at": now_iso(),
        "status": "pending",
        "duplicates": near_duplicates(settings, body, exclude_doc=replaces),
    }
    get_db(settings).collection("arlo_review").insert(item)
    return item


def approve(key: str, approved_by: str = "admin", settings: Settings | None = None) -> dict:
    settings = settings or get_settings()
    reviews = get_db(settings).collection("arlo_review")
    item = reviews.get(key)
    if not item or item["status"] != "pending":
        raise ReviewError("No pending item with that ID.")
    if item["kind"] == "url":
        source = target_source(item["url"], settings)
        links = [l for l in curated_links(settings) if l.get("doc_id") != item["native_id"]]
        conf = item.get("confluence") or {}
        links.append({
            "url": item["url"], "doc_id": item["native_id"], "title": item["title"], "category": item["category"],
            "version": item.get("version", ""), "source": source, "internal": True, "added_at": now_iso(),
            "approved_by": approved_by, "submitted_by": item.get("submitted_by", ""),
            # A Confluence space, or a page with every page below it (else a single page or URL).
            **({"scope": conf["scope"], "space": conf.get("space", ""), "include_children": conf["scope"] == "tree"}
               if conf else {}),
        })
        save_curated_links(links, settings)
        doc_id = item["native_id"]
    else:
        upload_id = item["replaces"].split(":", 1)[1] if item.get("replaces") else item["_key"]
        target_dir = settings.dropbox_dir / "uploads" / upload_id
        if target_dir.is_dir():
            shutil.rmtree(target_dir)  # the replaced version
        target_dir.mkdir(parents=True, exist_ok=True)
        src = settings.data_dir / item["file"]
        target = target_dir / item["filename"]
        shutil.move(str(src), target)
        shutil.rmtree(src.parent, ignore_errors=True)
        (target_dir / (item["filename"] + ".meta.json")).write_text(json.dumps({
            "id": upload_id, "title": item["title"], "category": item["category"], "version": item.get("version", ""),
            "submitted_by": item.get("submitted_by", ""), "approved_by": approved_by, "approved_at": now_iso(),
        }, indent=1), encoding="utf-8")
        source = "dropbox"
        doc_id = f"upload:{upload_id}"
    reviews.update({"_key": key, "status": "approved", "approved_by": approved_by, "decided_at": now_iso(),
                    "doc_id": doc_id, "file_name": file_name_for(doc_id)})
    return {"source": source, "doc_id": doc_id}


def reject(key: str, reason: str = "", decided_by: str = "admin", settings: Settings | None = None) -> None:
    settings = settings or get_settings()
    reviews = get_db(settings).collection("arlo_review")
    item = reviews.get(key)
    if not item or item["status"] != "pending":
        raise ReviewError("No pending item with that ID.")
    if item["kind"] == "upload":
        shutil.rmtree((settings.data_dir / item["file"]).parent, ignore_errors=True)
    reviews.update({"_key": key, "status": "rejected", "reason": reason, "decided_by": decided_by, "decided_at": now_iso()})


def list_items(status: str | None = "pending", limit: int = 100, settings: Settings | None = None) -> list[dict]:
    try:
        db = get_db(settings or get_settings(), create=False)
    except DatabaseMissing:
        return []
    return list(db.aql.execute(
        "FOR r IN arlo_review FILTER @s == null OR r.status == @s SORT r.submitted_at DESC LIMIT @l RETURN r",
        bind_vars={"s": status, "l": limit},
    ))


__all__ = ["submit_url", "submit_file", "approve", "reject", "list_items", "near_duplicates", "ReviewError", "slugify"]
