"""
The corpus folder (data/corpus: the manifest with every page's hash and each source's
sync cursor, plus the page files) kept in the database, so `arlo sync` can run in an
ephemeral container that starts with an empty disk every time.

    arlo_corpus_files   {_key, path: "manifest.json" | "arangodb-docs/...md", text, sha, encoding}
    arlo_categories     {_key: "corpus_snapshot", kind, snapshot, saved_at, files}

A sync restores the folder before collecting when the local copy is missing or another
runner saved a newer one, and saves it (changed files only) right after collecting.
Without that, every run would see all pages as new, and pages whose only change is
the "Last updated" date would be reloaded.
"""
from __future__ import annotations

import base64
import hashlib
import shutil
import uuid
from collections.abc import Callable
from pathlib import Path

from .documents import now_iso
from .settings import Settings
from .store import key_for

Log = Callable[[str], None]

COLLECTION = "arlo_corpus_files"
SNAPSHOT_KEY = "corpus_snapshot"
MARKER = ".snapshot"  # the snapshot id the local folder was saved as or restored from
BATCH_BYTES = 4_000_000


def _snapshot(db) -> dict | None:
    return db.collection("arlo_categories").get(SNAPSHOT_KEY)


def _local_marker(root: Path) -> str:
    marker = root / MARKER
    return marker.read_text(encoding="utf-8").strip() if marker.is_file() else ""


def _encode(data: bytes) -> tuple[str, str]:
    try:
        return data.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        return base64.b64encode(data).decode("ascii"), "base64"


def _local_files(root: Path) -> dict[str, Path]:
    return {p.relative_to(root).as_posix(): p for p in root.rglob("*") if p.is_file() and p.name != MARKER}


def save_corpus(db, settings: Settings, log: Log = print) -> dict:
    """Upload the files that differ from the stored copy, delete the ones gone, record a new snapshot."""
    root = settings.corpus_dir
    if not (root / "manifest.json").is_file():
        return {"skipped": "no local corpus"}
    stored = {r["path"]: r["sha"] for r in db.aql.execute(f"FOR f IN {COLLECTION} RETURN KEEP(f, 'path', 'sha')")}
    files = _local_files(root)
    batch, size, uploaded = [], 0, 0

    def send() -> None:
        nonlocal batch, size
        if batch:
            db.collection(COLLECTION).insert_many(batch, overwrite_mode="replace")
        batch, size = [], 0

    for rel, path in files.items():
        data = path.read_bytes()
        sha = hashlib.sha256(data).hexdigest()
        if stored.get(rel) == sha:
            continue
        text, encoding = _encode(data)
        batch.append({"_key": key_for(rel), "path": rel, "text": text, "sha": sha, "encoding": encoding})
        size += len(text)
        uploaded += 1
        if size >= BATCH_BYTES:
            send()
    send()
    gone = [{"_key": key_for(rel)} for rel in set(stored) - set(files)]
    for i in range(0, len(gone), 500):
        db.collection(COLLECTION).delete_many(gone[i : i + 500])
    previous = _snapshot(db)
    if not uploaded and not gone and previous and _local_marker(root) == previous["snapshot"]:
        log(f"   corpus state: unchanged ({len(files)} files)")
        return {"uploaded": 0, "removed": 0, "files": len(files), "snapshot": previous["snapshot"]}
    snapshot = uuid.uuid4().hex[:16]
    db.collection("arlo_categories").insert(
        {"_key": SNAPSHOT_KEY, "kind": "corpus_snapshot", "snapshot": snapshot, "saved_at": now_iso(), "files": len(files)},
        overwrite_mode="replace",
    )
    (root / MARKER).write_text(snapshot, encoding="utf-8")
    log(f"   corpus state: saved to the database ({uploaded} files uploaded, {len(gone)} removed, {len(files)} in all)")
    return {"uploaded": uploaded, "removed": len(gone), "files": len(files), "snapshot": snapshot}


def restore_corpus(db, settings: Settings, log: Log = print, force: bool = False) -> dict:
    """
    Replace the local corpus folder with the stored one when the local folder is missing
    or another runner saved since (its snapshot id differs). A local folder that was
    never saved (no marker) is kept: it is the newer one and gets saved after collecting.
    """
    root = settings.corpus_dir
    snap = _snapshot(db)
    if not snap:
        return {"skipped": "no stored corpus"}
    local = _local_marker(root)
    have_local = (root / "manifest.json").is_file()
    if not force and have_local and (not local or local == snap["snapshot"]):
        return {"skipped": "local corpus is current"}
    if root.exists():
        shutil.rmtree(root)
    root.mkdir(parents=True)
    count = 0
    for row in db.aql.execute(f"FOR f IN {COLLECTION} RETURN f", batch_size=200, stream=True):
        path = root / row["path"]
        if root.resolve() not in path.resolve().parents:
            continue  # never write outside the corpus folder
        path.parent.mkdir(parents=True, exist_ok=True)
        if row.get("encoding") == "base64":
            path.write_bytes(base64.b64decode(row["text"]))
        else:
            path.write_text(row["text"], encoding="utf-8")
        count += 1
    (root / MARKER).write_text(snap["snapshot"], encoding="utf-8")
    log(f"   corpus state: restored {count} files from the database (saved {snap['saved_at']})")
    return {"restored": count, "snapshot": snap["snapshot"], "saved_at": snap["saved_at"]}


def corpus_status(db, settings: Settings) -> dict:
    snap = _snapshot(db) or {}
    return {
        "stored_snapshot": snap.get("snapshot"),
        "stored_at": snap.get("saved_at"),
        "stored_files": snap.get("files"),
        "local_snapshot": _local_marker(settings.corpus_dir) or None,
        "local_manifest": (settings.corpus_dir / "manifest.json").is_file(),
    }
