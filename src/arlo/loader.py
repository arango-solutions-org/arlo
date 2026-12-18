"""
The loader (Part 2): push the corpus into CDP.

It compares the manifest (what was collected) with arlo_documents (what is
loaded) and applies only the difference, per category:

  new category      upload every document, build the corpus graph, run the
                    strategizer, apply our strategy (FullGraphRAG / VectorRAG
                    and entity types), import the knowledge graph
  existing category Incremental Graph Updates: insert new documents, replace
                    changed ones (their old chunks, entities and links go),
                    delete removed ones, then import only the new/changed
                    documents into the knowledge graph

Re-running it never duplicates anything, and it resumes where a failed run
stopped: each document's state (uploaded -> inserted -> loaded) is recorded.
"""
from __future__ import annotations

import time
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field

from .cdp import Platform, PlatformError, get_field
from .corpus import Corpus
from .documents import facts_only, now_iso
from .registry import Registry, load_registry
from .settings import Settings, get_settings
from .store import get_db, key_for, log_change

Log = Callable[[str], None]


@dataclass
class CategoryPlan:
    category: str
    add: list[str] = field(default_factory=list)  # doc_ids to upload + insert
    change: list[str] = field(default_factory=list)  # doc_ids to upload + replace
    pending: list[str] = field(default_factory=list)  # inserted earlier, not yet imported
    remove: list[dict] = field(default_factory=list)  # arlo_documents records to delete
    built: bool = False

    @property
    def empty(self) -> bool:
        return not (self.add or self.change or self.pending or self.remove)

    def summary(self) -> str:
        state = "built" if self.built else "new"
        return (
            f"{self.category} ({state}): +{len(self.add)} add, ~{len(self.change)} replace, "
            f"-{len(self.remove)} remove" + (f", {len(self.pending)} to import" if self.pending else "")
        )


UPDATE_BATCH = 25  # pages per incremental graph update
STALE_HASH = "stale"  # in the graph, but an older version than the corpus: replace


def plan_load(corpus: Corpus, loaded: dict[str, dict], built: set[str], categories: list[str] | None, max_new: int | None) -> dict[str, CategoryPlan]:
    plans: dict[str, CategoryPlan] = {}

    def plan(category: str) -> CategoryPlan:
        if category not in plans:
            plans[category] = CategoryPlan(category=category, built=category in built)
        return plans[category]

    desired = {d: m for d, m in corpus.documents.items()
               if (not categories or m["category"] in categories) and not facts_only(m)}
    for doc_id, meta in sorted(desired.items()):
        record = loaded.get(doc_id)
        p = plan(meta["category"])
        if record and record.get("category") != meta["category"]:
            # Moved to another category: remove from the old one, add to the new one.
            plan(record["category"]).remove.append(record)
            record = None
        if not p.built:
            # A category that is not built yet is built from all its documents at once.
            p.add.append(doc_id)
        elif not record or record.get("status") == "uploaded":
            p.add.append(doc_id)  # not in the corpus graph yet
        elif record.get("hash") != meta["hash"]:
            p.change.append(doc_id)  # new version: replace
        elif record.get("status") == "inserted":
            p.pending.append(doc_id)  # in the corpus graph, import still to do
        # else: loaded and unchanged, nothing to do

    for doc_id, record in loaded.items():
        if doc_id not in desired and (not categories or record["category"] in categories):
            plan(record["category"]).remove.append(record)

    if max_new is not None:
        for p in plans.values():
            p.add = p.add[:max_new]
    return {k: v for k, v in plans.items() if not v.empty}


def load(
    settings: Settings | None = None,
    registry: Registry | None = None,
    log: Log = print,
    run_id: str = "",
    categories: list[str] | None = None,
    dry_run: bool = False,
    max_new_per_category: int | None = None,
    smoke: bool = True,
) -> dict:
    settings = settings or get_settings()
    registry = registry or load_registry(settings.sources_file)
    corpus = Corpus(settings.corpus_dir)
    if dry_run:
        # A dry run only looks: on a server without Arlo's database yet, everything is "to add".
        from .store import DatabaseMissing

        try:
            db = get_db(settings, create=False)
        except DatabaseMissing:
            plans = plan_load(corpus, {}, set(), categories, max_new_per_category)
            _show_plans(plans, registry, corpus, log)
            return {"categories": {k: v.summary() for k, v in plans.items()}, "dry_run": True}
    else:
        db = get_db(settings)
    docs_col = db.collection("arlo_documents")
    loaded = {r["doc_id"]: r for r in db.aql.execute("FOR d IN arlo_documents RETURN d")}

    platform = Platform(settings, log=log)
    built = platform.built_categories(db)
    plans = plan_load(corpus, loaded, built, categories, max_new_per_category)

    _show_plans(plans, registry, corpus, log)
    summary = {"categories": {k: v.summary() for k, v in plans.items()}, "dry_run": dry_run}
    if dry_run or not plans:
        if not dry_run:
            platform.retriever(deploy=True)
            summary["marked_updated"] = _mark_updated(platform, db, log)
        return summary

    profile_id = platform.ensure_secret_profile()
    platform.ensure_autograph(profile_id)

    def record(doc_id: str, status: str, file_id: str) -> None:
        meta = corpus.documents[doc_id]
        _retry(docs_col.insert, log=log, *[
            {
                "_key": key_for(doc_id),
                "doc_id": doc_id,
                "status": status,
                "file_id": file_id,
                "updated_at": now_iso(),
                **{k: meta.get(k) for k in (
                    "title", "url", "category", "source", "product", "version", "lifecycle",
                    "last_modified", "hash", "file_name", "internal", "section", "extra",
                )},
            },
        ], overwrite_mode="update")

    def set_status(doc_ids: list[str], status: str) -> None:
        for doc_id in doc_ids:
            docs_col.update({"_key": key_for(doc_id), "status": status, "updated_at": now_iso()})

    def upload(doc_id: str) -> str:
        meta = corpus.documents[doc_id]
        file_id = _retry(
            platform.upload, log=log, *[
            corpus.path_for(meta),
            meta["file_name"],
            meta["category"],
            {
                # Documents without a public URL (internal ones) are cited with a link to Arlo's document page.
                "citable_url": meta["url"] if str(meta.get("url", "")).startswith("http")
                else f"{settings.public_url}/doc/{key_for(doc_id)}",
                "arlo_doc_id": doc_id,
                "title": meta.get("title", ""),
                "version": meta.get("version", ""),
                "product": meta.get("product", ""),
                "lifecycle": meta.get("lifecycle", ""),
                "last_modified": meta.get("last_modified", ""),
                "hash": meta.get("hash", ""),
            },
        ])
        return file_id

    results = {}
    for name in sorted(plans):
        p = plans[name]
        category = registry.category(name)
        log(f"== {name}: {p.summary()}")
        result = {"added": 0, "replaced": 0, "removed": 0, "imported": 0, "skipped": []}

        if not p.built:
            # Leftovers of an earlier attempt that are no longer wanted: just delete their files.
            stale = [r for r in p.remove if r.get("file_id")]
            if stale:
                platform.delete_files([r["file_id"] for r in stale])
            for r in p.remove:
                docs_col.delete(r["_key"], ignore_missing=True)
            if not p.add:
                continue
            # A new category: upload everything, then build, strategize, import.
            for i, doc_id in enumerate(p.add, 1):
                record(doc_id, "uploaded", upload(doc_id))
                if i % 50 == 0 or i == len(p.add):
                    log(f"   . uploaded {i}/{len(p.add)}")
            platform.build_category(name, incremental=False)
            set_status(p.add, "inserted")
            _strategize(platform, db, registry, name, log)
            loaded, missing = import_documents(platform, db, registry, name, p.add, log, whole_category=True)
            for doc_id in loaded:
                log_change(db, run_id, doc_id, "added", corpus.documents[doc_id], "loaded")
            result["added"] = len(loaded)
            result["skipped"].extend(missing)
        else:
            # An existing category: incremental graph updates.
            if p.remove:
                gone = [r for r in p.remove if r.get("status") in ("inserted", "loaded")]
                never = [r for r in p.remove if r.get("status") == "uploaded"]
                if gone:
                    deleted = platform.igu_delete(name, [r["file_id"] for r in gone])
                    if deleted["partitions_needing_recluster"]:
                        log(f"   ! partitions that changed a lot (consider `arlo recluster`): {deleted['partitions_needing_recluster']}")
                if never:
                    platform.delete_files([r["file_id"] for r in never if r.get("file_id")])
                for r in p.remove:
                    docs_col.delete(r["_key"], ignore_missing=True)
                    log_change(db, run_id, r["doc_id"], "removed", r, "loaded")
                result["removed"] = len(p.remove)
                log(f"   - removed {len(p.remove)}")

            to_import: list[str] = []
            if p.change:
                # In batches: one update of hundreds of pages can fail as a whole on the platform
                # ("delete failed and no artifacts are deleted"), and a failed batch then costs little.
                replaced, failed_docs, failures_in_a_row = 0, [], 0
                for i in range(0, len(p.change), UPDATE_BATCH):
                    batch = p.change[i : i + UPDATE_BATCH]
                    files = []
                    for doc_id in batch:
                        file_id = upload(doc_id)
                        files.append((corpus.documents[doc_id]["file_name"], file_id))
                        record(doc_id, "uploaded", file_id)
                    try:
                        outcome = platform.igu_update(name, files)
                        failures_in_a_row = 0
                    except PlatformError as exc:
                        log(f"   ! update of {len(batch)} pages failed: {exc}")
                        outcome = [{"file": n, "error": str(exc)} for n, _f in files]
                        failures_in_a_row += 1
                    failed = {get_field(f, "file") for f in outcome if get_field(f, "error")}
                    for doc_id in batch:
                        if corpus.documents[doc_id]["file_name"] in failed:
                            # The graph still has the previous version: replace it next time.
                            docs_col.update({"_key": key_for(doc_id), "status": "loaded", "hash": STALE_HASH})
                            failed_docs.append(doc_id)
                        else:
                            set_status([doc_id], "inserted")
                            to_import.append(doc_id)
                            replaced += 1
                    if failures_in_a_row >= 2:
                        rest = p.change[i + UPDATE_BATCH :]
                        log(f"   ! two updates in a row failed: stopping; {len(rest)} pages left for the next run")
                        failed_docs += rest
                        break
                result["replaced"] = replaced
                result["skipped"].extend(failed_docs)
                log(f"   ~ replaced {replaced}" + (f", {len(failed_docs)} not replaced (retried next run)" if failed_docs else ""))

            if p.add:
                files, by_name = [], {}
                for doc_id in p.add:
                    file_id = upload(doc_id)
                    record(doc_id, "uploaded", file_id)
                    name_ = corpus.documents[doc_id]["file_name"]
                    files.append((name_, file_id))
                    by_name[name_] = doc_id
                needs_strategy = False
                by_file = {f: d for (_n, f), d in zip(files, p.add)}
                inserted_now = 0
                for r in platform.igu_insert(name, files):
                    doc_id = by_name.get(get_field(r, "doc_name")) or by_file.get(get_field(r, "file_id"))
                    if not doc_id:
                        log(f"   ! unexpected insert result: {r}")
                        continue
                    if not get_field(r, "success"):
                        message = str(get_field(r, "error_message", ""))
                        if "exist" in message.lower() or "already" in message.lower():
                            set_status([doc_id], "inserted")  # inserted by an earlier, interrupted run
                            to_import.append(doc_id)
                            inserted_now += 1
                        else:
                            result["skipped"].append(doc_id)
                            log(f"   ! {get_field(r, 'doc_name')}: {message}")
                        continue
                    set_status([doc_id], "inserted")
                    to_import.append(doc_id)
                    inserted_now += 1
                    if not get_field(r, "cluster_key"):
                        log(f"   ! {get_field(r, 'doc_name')}: no similar cluster; a rebuild of `{name}` would place it")
                    elif not get_field(r, "rag_partition_id"):
                        needs_strategy = True
                if needs_strategy:
                    platform.strategize(name)
                    _apply_strategy(platform, db, registry, name)
                result["added"] = inserted_now
                log(f"   + inserted {inserted_now} of {len(p.add)}")

            to_import.extend(p.pending)
            if to_import:
                if not platform.strategies(db, name):
                    # Built, but the strategizer never ran (an interrupted first load).
                    platform.strategize(name)
                loaded, missing = import_documents(platform, db, registry, name, to_import, log)
                result["imported"] = len(loaded)
                result["skipped"].extend(missing)
                for doc_id in loaded:
                    change = "changed" if doc_id in p.change else "added"
                    log_change(db, run_id, doc_id, change, corpus.documents[doc_id], "loaded")

        db.collection("arlo_categories").insert(
            {"_key": name, "built": True, "last_load": now_iso(), "strategy": category.strategy}, overwrite_mode="update"
        )
        results[name] = result

    summary["results"] = results
    platform.retriever(deploy=True)
    summary["marked_updated"] = _mark_updated(platform, db, log)
    if smoke:
        from .smoke import run_smoke_tests

        summary["smoke"] = run_smoke_tests(settings=settings, log=log)
    return summary


def _mark_updated(platform: Platform, db, log: Log) -> bool:
    """Leave no "out of date" flag on the platform's knowledge graph card (see Platform.mark_updated)."""
    log("== knowledge graph status")
    try:
        return platform.mark_updated(db)
    except Exception as exc:  # noqa: BLE001 - a status flag must never fail a load
        log(f"   ! could not mark the knowledge graph updated: {exc}")
        return False


# A FullGraphRAG partition whose pages give the LLM nothing to link (a single short page, say)
# fails with "Insufficient data quality ... No relationships were extracted". Such a partition
# is switched to VectorRAG (recorded, so later loads keep it) and its documents are imported again.
THIN_PARTITION_ERRORS = ("insufficient data", "insufficient input data", "no relationships were extracted")


def partition_overrides(db, category: str) -> dict[str, str]:
    record = db.collection("arlo_categories").get(category) or {}
    return dict(record.get("partition_overrides") or {})


def _apply_strategy(platform: Platform, db, registry: Registry, category: str) -> None:
    platform.apply_strategy(
        db, category, registry.category(category).strategy, registry.entity_types_for(category),
        partition_overrides(db, category),
    )


def _strategize(platform: Platform, db, registry: Registry, category: str, log: Log) -> None:
    if not platform.strategies(db, category):
        log("   . the strategizer reads the clusters and proposes a strategy ...")
        platform.strategize(category)
    _apply_strategy(platform, db, registry, category)


def _set_status(db, doc_ids: list[str], status: str) -> None:
    docs = db.collection("arlo_documents")
    for doc_id in doc_ids:
        docs.update({"_key": key_for(doc_id), "status": status, "updated_at": now_iso()})


def import_documents(
    platform: Platform, db, registry: Registry, category: str, doc_ids: list[str], log: Log,
    whole_category: bool = False,
) -> tuple[list[str], list[str]]:
    """
    Import documents (already uploaded and in the corpus graph) into the knowledge graph.

    Never pays twice: documents already in AutoGraph's Documents are only marked loaded.
    The rest are imported (the whole category on a first build, by file ID otherwise);
    partitions too thin for a graph fall back to VectorRAG and are retried once.
    Returns (loaded, not loaded). Not-loaded documents stay "inserted" for the next load.
    """
    files = {doc_id: _file_id(db, doc_id) for doc_id in doc_ids}
    already = platform.imported_file_ids(db, list(files.values()))
    todo = [d for d in doc_ids if files[d] not in already]
    if len(todo) < len(doc_ids):
        log(f"   = {len(doc_ids) - len(todo)} documents are already in the knowledge graph")
    for attempt in (1, 2):
        if not todo:
            break
        _apply_strategy(platform, db, registry, category)
        if whole_category and attempt == 1 and len(todo) == len(doc_ids):
            log("   . importing (FullGraphRAG partitions have the LLM read every chunk; this is the long step) ...")
            status = platform.orchestrate_categories([category])
        else:
            log(f"   . importing {len(todo)} documents ...")
            status = platform.orchestrate_files([files[d] for d in todo])
        imported = platform.imported_file_ids(db, [files[d] for d in todo])
        todo = [d for d in todo if files[d] not in imported]
        failures = platform.strategy_failures(status)
        thin = [
            f for f in failures
            if f["strategy"] == "FullGraphRAG" and any(k in f["error"].lower() for k in THIN_PARTITION_ERRORS)
        ]
        for f in failures:
            if f in thin and attempt == 1 and todo:
                log(f"   . partition {f['partition']} is too thin for a knowledge graph (no relationships found)")
            else:
                log(f"   ! partition {f['partition']} ({f['strategy']}) failed: {f['error'][:300]}")
        if not todo or not thin or attempt == 2:
            break
        overrides = partition_overrides(db, category)
        overrides.update({f["partition"]: "VectorRAG" for f in thin})
        db.collection("arlo_categories").insert(
            {"_key": category, "partition_overrides": overrides}, overwrite_mode="update"
        )
        log(f"   . {len(thin)} partition(s) too thin for a knowledge graph: VectorRAG instead; importing their documents again")
    loaded = [d for d in doc_ids if d not in todo]
    _set_status(db, loaded, "loaded")
    log(f"   + {len(loaded)} of {len(doc_ids)} documents in the knowledge graph")
    if todo:
        log(f"   ! {len(todo)} documents not imported; they stay pending and the next load retries them")
    return loaded, todo


def _retry(fn, *args, attempts: int = 4, log: Log = print, **kwargs):
    """Call fn, retrying network timeouts and dropped connections (the server is shared and sometimes slow)."""
    import requests
    import urllib3

    transient = (requests.exceptions.ConnectionError, requests.exceptions.Timeout, urllib3.exceptions.HTTPError, TimeoutError)
    for attempt in range(1, attempts + 1):
        try:
            return fn(*args, **kwargs)
        except transient as exc:
            if attempt == attempts:
                raise
            wait = 30 * attempt
            log(f"   ! network problem ({type(exc).__name__}); retrying in {wait}s ({attempt}/{attempts - 1})")
            time.sleep(wait)


def _show_plans(plans, registry: Registry, corpus: Corpus, log: Log) -> None:
    log("== load into CDP")
    if not plans:
        log("   = everything is already loaded")
    for p in plans.values():
        cat = registry.category(p.category)
        tokens = sum(_approx_tokens(corpus, d) for d in p.add + p.change)
        log(f"   {p.summary()}  [{cat.strategy}, ~{tokens:,} tokens to process]")


def _file_id(db, doc_id: str) -> str:
    record = db.collection("arlo_documents").get(key_for(doc_id))
    return (record or {}).get("file_id", "")


def _approx_tokens(corpus: Corpus, doc_id: str) -> int:
    path = corpus.path_for(corpus.documents[doc_id])
    return path.stat().st_size // 4 if path.is_file() else 0


def resume_categories(settings: Settings | None = None, log: Log = print) -> None:
    """Finish categories that were built but whose import never completed (e.g. after a crash)."""
    settings = settings or get_settings()
    registry = load_registry(settings.sources_file)
    db = get_db(settings)
    platform = Platform(settings, log=log)
    pending = defaultdict(list)
    for row in db.aql.execute("FOR d IN arlo_documents FILTER d.status == 'inserted' RETURN d"):
        pending[row["category"]].append(row["doc_id"])
    for category, doc_ids in pending.items():
        log(f"== finishing {category}: {len(doc_ids)} documents waiting for import")
        if not platform.strategies(db, category):
            platform.strategize(category)
        import_documents(platform, db, registry, category, doc_ids, log)
