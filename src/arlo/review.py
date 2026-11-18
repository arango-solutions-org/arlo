"""
The review queue (Part 1.3): documents added from the admin page wait here
until a curator approves them. Nothing is loaded without approval.

  URL      fetched straight away (with the configured credentials for GitHub,
           Jira, Confluence or Drive) so the curator sees a preview; on
           approval it joins the curated-links source and is re-fetched on every sync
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
from .fetchers import fetch_url
from .settings import Settings, get_settings
from .store import DatabaseMissing, get_db

DUPLICATE_THRESHOLD = 0.8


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


def submit_url(url: str, submitted_by: str = "", category: str = "internal", version: str = "", note: str = "",
               settings: Settings | None = None) -> dict:
    settings = settings or get_settings()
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
        links_file = settings.curated_links_file
        links = json.loads(links_file.read_text(encoding="utf-8")) if links_file.is_file() else []
        links = [l for l in links if l.get("doc_id") != item["native_id"]]
        links.append({
            "url": item["url"], "doc_id": item["native_id"], "title": item["title"], "category": item["category"],
            "version": item.get("version", ""), "added_at": now_iso(), "approved_by": approved_by,
            "submitted_by": item.get("submitted_by", ""),
        })
        links_file.parent.mkdir(parents=True, exist_ok=True)
        links_file.write_text(json.dumps(links, indent=1), encoding="utf-8")
        source = "curated-links"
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
