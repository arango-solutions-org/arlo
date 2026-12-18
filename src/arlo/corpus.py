"""
The local corpus: one Markdown file per document, plus a manifest.

    data/corpus/<source>/<file name>.md     the rendered text that gets loaded
    data/corpus/manifest.json               every document, its metadata and hash,
                                            and each source's sync cursor

The manifest is the record of what was *collected*. What is *loaded* into CDP
is tracked separately in the database (arlo_documents), so the loader can
always compute the difference and re-running it never duplicates anything.
"""
from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from .documents import Document, change_key, now_iso


@dataclass
class ChangeSet:
    source: str
    added: list[str] = field(default_factory=list)
    changed: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    unchanged: int = 0
    errors: list[str] = field(default_factory=list)
    note: str = ""

    @property
    def total_changes(self) -> int:
        return len(self.added) + len(self.changed) + len(self.removed)

    def summary(self) -> str:
        text = (
            f"{self.source}: +{len(self.added)} added, ~{len(self.changed)} changed, "
            f"-{len(self.removed)} removed, {self.unchanged} unchanged"
        )
        if self.errors:
            text += f", {len(self.errors)} errors"
        if self.note:
            text += f" ({self.note})"
        return text

    def as_dict(self) -> dict:
        return {
            "source": self.source,
            "added": self.added,
            "changed": self.changed,
            "removed": self.removed,
            "unchanged": self.unchanged,
            "errors": self.errors,
            "note": self.note,
        }


class Corpus:
    def __init__(self, root: Path):
        self.root = root
        self.manifest_path = root / "manifest.json"
        self.root.mkdir(parents=True, exist_ok=True)
        self._data = self._read()

    # ------------------------------------------------------------------ manifest
    def _read(self) -> dict:
        if self.manifest_path.is_file():
            data = json.loads(self.manifest_path.read_text(encoding="utf-8"))
        else:
            data = {}
        data.setdefault("format", 1)
        data.setdefault("documents", {})
        data.setdefault("sources", {})
        return data

    def save(self) -> None:
        self._data["updated_at"] = now_iso()
        # Write atomically, so a crash never leaves a half-written manifest.
        fd, tmp = tempfile.mkstemp(dir=self.root, prefix=".manifest-", suffix=".json")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(self._data, handle, indent=1, sort_keys=True)
        os.replace(tmp, self.manifest_path)

    @property
    def documents(self) -> dict[str, dict]:
        return self._data["documents"]

    def documents_of(self, source: str) -> dict[str, dict]:
        return {k: v for k, v in self.documents.items() if v.get("source") == source}

    def cursor(self, source: str) -> dict:
        return self._data["sources"].setdefault(source, {})

    def set_cursor(self, source: str, **values) -> None:
        self.cursor(source).update(values)

    # ------------------------------------------------------------------ documents
    def path_for(self, meta: dict) -> Path:
        return self.root / meta["source"] / meta["file_name"]

    def read_text(self, doc_id: str) -> str:
        meta = self.documents[doc_id]
        return self.path_for(meta).read_text(encoding="utf-8")

    def upsert(self, doc: Document) -> str:
        """Store a document. Returns 'added', 'changed' or 'unchanged'."""
        meta = doc.metadata()
        old = self.documents.get(doc.doc_id)
        if old and old.get("source") != doc.source:
            # The document moved to another source (sources merged or renamed): move its file along,
            # so it is compared as usual instead of looking new here and orphaned there.
            moved = {**old, "source": doc.source}
            src, dst = self.path_for(old), self.path_for(moved)
            if src.is_file() and not dst.is_file():
                dst.parent.mkdir(parents=True, exist_ok=True)
                src.replace(dst)
            old = self.documents[doc.doc_id] = moved
        path = self.path_for(meta)
        if old and old.get("hash") == meta["hash"] and path.is_file():
            # Keep the metadata fresh (e.g. a tag) without counting it as a change.
            meta["collected_at"] = old.get("collected_at", now_iso())
            meta["changed_at"] = old.get("changed_at", meta["collected_at"])
            self.documents[doc.doc_id] = meta
            return "unchanged"
        if old and self.path_for(old).is_file() and self._change_key(old) == meta["change_key"]:
            # Only the date or tooling noise moved: keep the stored version (the one
            # that is loaded), so the loader and the timeline see no change either.
            return "unchanged"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(doc.render(), encoding="utf-8")
        if old and old.get("file_name") != meta["file_name"]:
            stale = self.path_for(old)
            if stale.is_file():
                stale.unlink()
        now = now_iso()
        meta["collected_at"] = old.get("collected_at", now) if old else now
        meta["changed_at"] = now
        self.documents[doc.doc_id] = meta
        return "changed" if old else "added"

    def _change_key(self, meta: dict) -> str:
        """The stored version's change key (computed from its file for manifests older than the key)."""
        if not meta.get("change_key"):
            path = self.path_for(meta)
            if not path.is_file():
                return ""
            meta["change_key"] = change_key(path.read_text(encoding="utf-8"))
        return meta["change_key"]

    def remove(self, doc_id: str) -> bool:
        meta = self.documents.pop(doc_id, None)
        if not meta:
            return False
        path = self.path_for(meta)
        if path.is_file():
            path.unlink()
        return True

    def stats(self) -> dict:
        by_category: dict[str, int] = {}
        by_source: dict[str, int] = {}
        size = 0
        for meta in self.documents.values():
            by_category[meta["category"]] = by_category.get(meta["category"], 0) + 1
            by_source[meta["source"]] = by_source.get(meta["source"], 0) + 1
            path = self.path_for(meta)
            if path.is_file():
                size += path.stat().st_size
        return {
            "documents": len(self.documents),
            "bytes": size,
            "approx_tokens": size // 4,
            "by_category": dict(sorted(by_category.items())),
            "by_source": dict(sorted(by_source.items())),
        }
