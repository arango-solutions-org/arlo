"""
Arlo's own collections, in the same database as the knowledge graph.

    arlo_documents       what is loaded into CDP: one per document, with its hash and File Manager ID
    arlo_categories      per category: built yet? last load?
    arlo_sync_runs       one per `arlo sync` / Sync now: what was collected and loaded
    arlo_changes         every added / changed / removed document, and when
    arlo_review          the review queue for documents added from the admin page
    arlo_features        feature timeline: AQL functions, APIs, options, features ...
    arlo_versions        versions (3.10, 3.11.0, 4.0 ...)
    arlo_feature_events  edge: feature -> version, with event introduced | deprecated | removed | changed
    arlo_feature_links   edge: feature -> feature, replaced_by
    arlo_timeline        the named graph over the four above

AutoGraph's collections use the project prefix (arlokb_*); ours use arlo_*.
"""
from __future__ import annotations

import hashlib
import threading
from functools import lru_cache

from arango import ArangoClient
from arango.database import StandardDatabase

from .settings import Settings, get_settings

DOCUMENT_COLLECTIONS = [
    "arlo_documents",
    "arlo_categories",
    "arlo_sync_runs",
    "arlo_changes",
    "arlo_review",
    "arlo_features",
    "arlo_versions",
]
EDGE_COLLECTIONS = ["arlo_feature_events", "arlo_feature_links"]
TIMELINE_GRAPH = "arlo_timeline"

_lock = threading.Lock()


class DatabaseMissing(RuntimeError):
    """Arlo's database is not on the server yet (nothing loaded)."""


def key_for(text: str) -> str:
    """A valid, stable document key for any string ID."""
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


def _client(settings: Settings) -> ArangoClient:
    return ArangoClient(hosts=settings.arango_url, verify_override=settings.verify_tls, request_timeout=300)


def system_db(settings: Settings | None = None) -> StandardDatabase:
    settings = settings or get_settings()
    settings.require_platform()
    return _client(settings).db("_system", username=settings.arango_username, password=settings.arango_password)


@lru_cache(maxsize=4)
def _db(url: str, db_name: str) -> StandardDatabase:
    settings = get_settings()
    return _client(settings).db(db_name, username=settings.arango_username, password=settings.arango_password)


def get_db(settings: Settings | None = None, create: bool = True) -> StandardDatabase:
    """The Arlo database, created with Arlo's collections on first use."""
    settings = settings or get_settings()
    settings.require_platform()
    if settings.db_name in _schema_ready:
        return _db(settings.arango_url, settings.db_name)
    with _lock:
        sys_db = system_db(settings)
        if not sys_db.has_database(settings.db_name):
            if not create:
                raise DatabaseMissing(f"Database {settings.db_name!r} does not exist yet. Run `arlo load` first.")
            sys_db.create_database(settings.db_name)
        db = _db(settings.arango_url, settings.db_name)
        ensure_schema(db)
        return db


_schema_ready: set[str] = set()


def ensure_schema(db: StandardDatabase) -> None:
    if db.name in _schema_ready:
        return
    for name in DOCUMENT_COLLECTIONS:
        if not db.has_collection(name):
            db.create_collection(name)
    for name in EDGE_COLLECTIONS:
        if not db.has_collection(name):
            db.create_collection(name, edge=True)
    db.collection("arlo_documents").add_persistent_index(["url"], sparse=True)
    db.collection("arlo_documents").add_persistent_index(["category", "status"])
    db.collection("arlo_documents").add_persistent_index(["file_name"], sparse=True)
    db.collection("arlo_changes").add_persistent_index(["at"])
    db.collection("arlo_sync_runs").add_persistent_index(["started_at"])
    db.collection("arlo_review").add_persistent_index(["status", "submitted_at"])
    db.collection("arlo_features").add_persistent_index(["name_lower"])
    if not db.has_graph(TIMELINE_GRAPH):
        db.create_graph(
            TIMELINE_GRAPH,
            edge_definitions=[
                {
                    "edge_collection": "arlo_feature_events",
                    "from_vertex_collections": ["arlo_features"],
                    "to_vertex_collections": ["arlo_versions"],
                },
                {
                    "edge_collection": "arlo_feature_links",
                    "from_vertex_collections": ["arlo_features"],
                    "to_vertex_collections": ["arlo_features"],
                },
            ],
        )
    _schema_ready.add(db.name)


# ---------------------------------------------------------------------------- helpers
def log_change(db: StandardDatabase, run_id: str, doc_id: str, change: str, meta: dict | None, stage: str) -> None:
    meta = meta or {}
    from .documents import now_iso

    db.collection("arlo_changes").insert(
        {
            "run_id": run_id,
            "doc_id": doc_id,
            "change": change,  # added | changed | removed
            "stage": stage,  # collected | loaded
            "at": now_iso(),
            "title": meta.get("title", ""),
            "source": meta.get("source", ""),
            "category": meta.get("category", ""),
            "url": meta.get("url", ""),
            "hash": meta.get("hash", ""),
        }
    )


def recent(db: StandardDatabase, collection: str, sort_field: str, limit: int = 50) -> list[dict]:
    return list(
        db.aql.execute(
            f"FOR d IN {collection} SORT d.{sort_field} DESC LIMIT @limit RETURN d",
            bind_vars={"limit": limit},
        )
    )
