"""
`arlo sync`: pull changes from every approved source, then load them into CDP.

    collect   run each source's connector, normalise, hash, update the corpus folder
              and manifest; record what was added, changed and removed
    load      push the differences into CDP (see loader.py)
    timeline  update the feature timeline from changed release notes (see timeline.py)

With ARLO_CORPUS_IN_DB (the default) the corpus folder is restored from the database
before collecting and saved back right after (state.py), so a sync can run in an
ephemeral container.

Only one sync runs at a time (a lock file), whether started from cron, the CLI
or the admin page's Sync now button: they all run this same code.
"""
from __future__ import annotations

import fcntl
import json
import threading
import time
import traceback
import uuid
from collections.abc import Callable
from contextlib import ExitStack, contextmanager

from .connectors import CONNECTORS
from .corpus import ChangeSet, Corpus
from .documents import now_iso
from .registry import Registry, load_registry
from .settings import Settings, get_settings

Log = Callable[[str], None]


class SyncBusy(RuntimeError):
    pass


@contextmanager
def sync_lock(settings: Settings):
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    handle = open(settings.data_dir / ".sync.lock", "w")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        handle.close()
        raise SyncBusy("Another sync is already running.") from exc
    try:
        yield
    finally:
        fcntl.flock(handle, fcntl.LOCK_UN)
        handle.close()


def collect(
    settings: Settings,
    registry: Registry,
    corpus: Corpus,
    only: list[str] | None = None,
    full: bool = False,
    log: Log = print,
) -> list[ChangeSet]:
    """Run the connectors and update the corpus. Returns one ChangeSet per source."""
    results = []
    sources = [s for s in registry.ingested() if not only or s.name in only]  # live (mcp) sources are not collected
    if only:
        unknown = set(only) - {s.name for s in registry.sources}
        if unknown:
            raise SystemExit(f"Unknown source(s): {', '.join(sorted(unknown))}")
        disabled = [s.name for s in registry.sources if s.name in only and not s.enabled]
        if disabled:
            log(f"! skipping disabled source(s): {', '.join(disabled)}")

    pending_removals: list[tuple[ChangeSet, str, str]] = []
    for source in sources:
        changes = ChangeSet(source=source.name)
        connector_cls = CONNECTORS.get(source.type)
        if not connector_cls:
            changes.errors.append(f"unknown source type {source.type!r}")
            results.append(changes)
            continue
        known = corpus.documents_of(source.name)
        log(f"== {source.name} ({source.type})")
        try:
            connector = connector_cls(source, settings, dict(corpus.cursor(source.name)), known, full=full)
            result = connector.collect()
        except Exception as exc:
            changes.errors.append(f"{type(exc).__name__}: {exc}")
            log(f"   ! {source.name} failed: {exc}")
            results.append(changes)
            continue

        for doc in result.documents:
            if doc.category not in registry.categories:
                changes.errors.append(f"{doc.doc_id}: category {doc.category!r} is not defined in the registry")
                continue
            outcome = corpus.upsert(doc)
            if outcome == "added":
                changes.added.append(doc.doc_id)
            elif outcome == "changed":
                changes.changed.append(doc.doc_id)
            else:
                changes.unchanged += 1

        removed = set(result.removed_ids)
        if result.present_ids is not None:
            removed |= set(known) - result.present_ids
        # Removed once every source has run: a document another source takes in this run moved, it is not gone.
        pending_removals.extend((changes, source.name, doc_id) for doc_id in sorted(removed) if doc_id in known)

        changes.errors.extend(result.errors)
        changes.note = result.note
        corpus.set_cursor(source.name, **result.cursor, last_sync=now_iso())
        corpus.save()
        log(f"   {changes.summary()}")
        for error in changes.errors[:10]:
            log(f"   ! {error}")
        results.append(changes)

    if pending_removals:
        for changes, source_name, doc_id in pending_removals:
            meta = corpus.documents.get(doc_id)
            if meta and meta.get("source") == source_name and corpus.remove(doc_id):
                changes.removed.append(doc_id)
                log(f"   {source_name}: removed {doc_id}")
        corpus.save()

    # Documents of sources that are no longer in the registry are removed.
    registered = {s.name for s in registry.sources}
    orphans = [doc_id for doc_id, meta in corpus.documents.items() if meta.get("source") not in registered]
    if orphans and not only:
        changes = ChangeSet(source="(removed from registry)")
        for doc_id in orphans:
            corpus.remove(doc_id)
            changes.removed.append(doc_id)
        corpus.save()
        log(f"   {changes.summary()}")
        results.append(changes)
    return results


LOCK_KEY = "lock_sync"
LOCK_TTL = 900  # seconds without a heartbeat before a lock counts as abandoned (a killed pod)


@contextmanager
def db_lock(db, holder: str):
    """
    One sync at a time across machines (a laptop, the platform's service, a cron job):
    a lock document with a heartbeat. A holder that died leaves it to expire.
    """
    import socket

    from arango.exceptions import DocumentInsertError

    col = db.collection("arlo_categories")
    doc = {"_key": LOCK_KEY, "kind": "lock", "holder": holder, "host": socket.gethostname(),
           "started_at": now_iso(), "expires": time.time() + LOCK_TTL}
    try:
        col.insert(doc)
    except DocumentInsertError:
        current = col.get(LOCK_KEY) or {}
        if current.get("expires", 0) > time.time():
            raise SyncBusy(f"Another sync is running (on {current.get('host')}, since {current.get('started_at')}).")
        col.replace(doc | {"_rev": current["_rev"]}, check_rev=True)  # take over an abandoned lock
    stop = threading.Event()

    def heartbeat() -> None:
        while not stop.wait(60):
            try:
                col.update({"_key": LOCK_KEY, "expires": time.time() + LOCK_TTL})
            except Exception:
                pass

    beat = threading.Thread(target=heartbeat, daemon=True)
    beat.start()
    try:
        yield
    finally:
        stop.set()
        try:
            if (col.get(LOCK_KEY) or {}).get("holder") == holder:
                col.delete(LOCK_KEY)
        except Exception:
            pass


def run_sync(
    sources: list[str] | None = None,
    full: bool = False,
    load: bool = True,
    timeline: bool = True,
    trigger: str = "cli",
    log: Log = print,
    settings: Settings | None = None,
    load_options: dict | None = None,
) -> dict:
    """The whole sync, as `arlo sync` and the admin page's Sync now run it."""
    settings = settings or get_settings()
    registry = load_registry(settings.sources_file, _try_db(settings, lambda _m: None))  # with on/off from the admin page
    run = {
        "_key": uuid.uuid4().hex[:16],
        "trigger": trigger,
        "sources": sources or "all",
        "full": full,
        "started_at": now_iso(),
        "status": "running",
        "collect": [],
        "load": None,
        "timeline": None,
        "log": [],
    }

    def say(message: str) -> None:
        run["log"].append(message)
        log(message)

    db = _try_db(settings, say)
    if db is not None:
        db.collection("arlo_sync_runs").insert(_without_log(run))

    locks = ExitStack()
    try:
        locks.enter_context(sync_lock(settings))
        if db is not None:
            locks.enter_context(db_lock(db, run["_key"]))
    except SyncBusy as exc:
        locks.close()
        run.update(status="busy", error=str(exc), finished_at=now_iso())
        say(f"! {exc}")
        if db is not None:
            db.collection("arlo_sync_runs").update(_without_log(run, keep_tail=50))
        raise
    with locks:
        try:
            if db is not None and settings.corpus_in_db:
                from .state import restore_corpus

                restore_corpus(db, settings, say)  # an ephemeral container starts empty
            corpus = Corpus(settings.corpus_dir)
            changesets = collect(settings, registry, corpus, only=sources, full=full, log=say)
            if db is not None and settings.corpus_in_db:
                from .state import save_corpus

                save_corpus(db, settings, say)
            run["collect"] = [c.as_dict() for c in changesets]
            if db is not None:
                from .store import log_change

                for c in changesets:
                    for change in ("added", "changed", "removed"):
                        for doc_id in getattr(c, change):
                            meta = corpus.documents.get(doc_id, {"source": c.source})
                            log_change(db, run["_key"], doc_id, change, meta, "collected")
            if load:
                from .loader import load as load_corpus

                run["load"] = load_corpus(settings=settings, registry=registry, log=say, run_id=run["_key"], **(load_options or {}))
            if timeline and load:
                from .timeline import update_timeline

                changed = [d for c in changesets for d in (c.added + c.changed)]
                run["timeline"] = update_timeline(settings=settings, changed_doc_ids=changed, log=say)
            run["status"] = "ok" if not any(c.errors for c in changesets) else "ok with errors"
        except Exception as exc:
            run["status"] = "failed"
            run["error"] = f"{type(exc).__name__}: {exc}"
            say(f"! sync failed: {exc}")
            say(traceback.format_exc(limit=5))
            raise
        finally:
            run["finished_at"] = now_iso()
            _append_local_log(settings, run)
            if db is not None:
                try:
                    db.collection("arlo_sync_runs").update(_without_log(run, keep_tail=200))
                except Exception:  # never hide the real error
                    pass
    return run


def _try_db(settings: Settings, log: Log):
    try:
        from .store import get_db

        return get_db(settings)
    except (Exception, SystemExit) as exc:  # platform down: collecting still works
        log(f"! database not reachable ({exc}); the sync log goes to data/sync_log.jsonl only")
        return None


def _without_log(run: dict, keep_tail: int = 0) -> dict:
    data = dict(run)
    data["log"] = run["log"][-keep_tail:] if keep_tail else []
    return data


def _append_local_log(settings: Settings, run: dict) -> None:
    with open(settings.data_dir / "sync_log.jsonl", "a", encoding="utf-8") as handle:
        handle.write(json.dumps(_without_log(run, keep_tail=50), default=str) + "\n")
