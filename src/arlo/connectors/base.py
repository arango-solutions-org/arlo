"""
The connector interface.

Each source type (git, web, drop folder, links, Jira, Confluence, Google Drive,
and later Salesforce or HR) is a small class that produces Documents in the
shared format. The sync engine does the rest: hashing, the manifest, deciding
what was added, changed or removed.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from ..documents import Document
from ..registry import Source
from ..settings import Settings


@dataclass
class CollectResult:
    # Documents to store (new, or possibly changed: the hash decides).
    documents: list[Document] = field(default_factory=list)
    # Every ID that exists at the source right now, when the connector saw a full
    # listing. Anything of this source in the manifest but not here was deleted.
    present_ids: set[str] | None = None
    # IDs the connector knows were deleted (incremental runs, e.g. a git diff).
    removed_ids: set[str] = field(default_factory=set)
    # Sync state to remember for next time (last commit, last updated timestamp, ...).
    cursor: dict = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    note: str = ""


class Connector:
    """Base class. Subclasses implement collect()."""

    type_name = "base"

    def __init__(self, source: Source, settings: Settings, cursor: dict, known: dict[str, dict], full: bool = False):
        self.source = source
        self.settings = settings
        self.options = source.options
        self.cursor = cursor  # what the last run stored
        self.known = known  # this source's documents in the manifest: {doc_id: metadata}
        self.full = full  # ignore the cursor and look at everything

    def opt(self, key: str, default=None):
        return self.options.get(key, default)

    def collect(self) -> CollectResult:  # pragma: no cover - interface
        raise NotImplementedError

    # Helpers shared by connectors that put every document in one category.
    def base_fields(self) -> dict:
        return {
            "source": self.source.name,
            "category": self.opt("category", "internal"),
            "product": self.opt("product", "internal" if self.source.internal else ""),
            "version": str(self.opt("version", "") or ""),
            "lifecycle": self.opt("lifecycle", "released"),
            "internal": self.source.internal,
        }
