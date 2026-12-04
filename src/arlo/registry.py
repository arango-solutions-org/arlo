"""
The source registry: the list of approved sources (Part 1.3).

Only sources listed here are synced. Each has an owner and a schedule; the
schedule is informational (cron or a Kubernetes CronJob runs `arlo sync`).

Sources of type `mcp` are not synced: Arlo asks them at question time (live.py).

On/off from the admin page is kept in the database (arlo_categories, key
"source_settings"), so it survives a redeploy or restart of the platform service, whose
copy of this file comes from the deployed package. load_registry(path, db) applies it.

It also lists the AutoGraph categories and how each is processed:
FullGraphRAG (a knowledge graph: rich, costs LLM calls per chunk) or
VectorRAG (chunks and vectors only: cheap).
"""
from __future__ import annotations

import threading
from dataclasses import dataclass, field
from pathlib import Path

import yaml

_LOCK = threading.Lock()


@dataclass
class Source:
    name: str
    type: str
    enabled: bool = True
    owner: str = ""
    schedule: str = "weekly"
    description: str = ""
    internal: bool = False
    options: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        data = {
            "name": self.name,
            "type": self.type,
            "enabled": self.enabled,
            "owner": self.owner,
            "schedule": self.schedule,
            "description": self.description,
        }
        if self.internal:
            data["internal"] = True
        data.update(self.options)
        return data


@dataclass
class Category:
    name: str
    strategy: str = "FullGraphRAG"  # FullGraphRAG | VectorRAG | auto
    entity_types: str | list[str] = "docs"  # a preset name, a list, or "auto"
    description: str = ""
    label: str = ""  # the data set's name for readers (Ask Arlo's "Data loaded")


@dataclass
class Product:
    key: str  # as in arlo_versions.product: "arangodb", "cdp"
    name: str = ""
    current: str = "auto"  # the current stable release line, or "auto": from the release history
    # How release lines sort (versions.py): numeric_sequential (3.9 < 3.12), alpha_sequential
    # (by name: "Arctic" < "Badger"), or arbitrary (the `versions` list, then release dates).
    version_order: str = "numeric_sequential"
    versions: list[str] = field(default_factory=list)  # the order for "arbitrary" (oldest first)

    @property
    def short(self) -> str:
        """The name in short: its abbreviation in parentheses ("... Platform (CDP)" -> "CDP"), or the name."""
        import re

        found = re.search(r"\(([^)]+)\)\s*$", self.name or "")
        return found.group(1) if found else (self.name or self.key)


@dataclass
class Registry:
    path: Path
    sources: list[Source]
    categories: dict[str, Category]
    entity_presets: dict[str, list[str]]
    raw: dict
    products: dict[str, Product] = field(default_factory=dict)  # in file order: the first is the main product

    def get(self, name: str) -> Source:
        for source in self.sources:
            if source.name == name:
                return source
        raise KeyError(f"No source named {name!r} in {self.path}")

    def enabled(self) -> list[Source]:
        return [s for s in self.sources if s.enabled]

    def ingested(self) -> list[Source]:
        """The enabled sources a sync collects and loads (not the live ones)."""
        return [s for s in self.enabled() if s.type != LIVE_TYPE]

    def live(self) -> list[Source]:
        """The enabled sources asked at question time (type mcp)."""
        return [s for s in self.enabled() if s.type == LIVE_TYPE]

    def category(self, name: str) -> Category:
        return self.categories.get(name) or Category(name=name)

    def entity_types_for(self, category: str) -> list[str] | None:
        """The entity types to force for a category, or None to keep the strategizer's proposal."""
        spec = self.category(category).entity_types
        if spec in (None, "", "auto"):
            return None
        if isinstance(spec, list):
            return [str(t).upper() for t in spec]
        return self.entity_presets.get(str(spec))

    # ------------------------------------------------------------------ editing
    def set_enabled(self, name: str, enabled: bool, db=None) -> None:
        """Switch a source on or off: in the database when there is one (it outlives the file), and in the file."""
        self.get(name).enabled = enabled
        if db is not None:
            doc = db.collection(SETTINGS_COLLECTION).get(SETTINGS_KEY) or {"_key": SETTINGS_KEY, "enabled": {}}
            doc.setdefault("enabled", {})[name] = enabled
            db.collection(SETTINGS_COLLECTION).insert(doc, overwrite=True)
        try:
            self.save()
        except OSError:  # a read-only package: the database copy is enough
            if db is None:
                raise

    def upsert_source(self, source: Source) -> None:
        for i, existing in enumerate(self.sources):
            if existing.name == source.name:
                self.sources[i] = source
                break
        else:
            self.sources.append(source)
        self.save()

    def save(self) -> None:
        with _LOCK:
            data = dict(self.raw)
            data["sources"] = [s.as_dict() for s in self.sources]
            header = (
                "# Arlo source registry: only the sources listed here are synced.\n"
                "# Edited by hand or from the admin page. See README.md for the options of each type.\n"
            )
            self.path.write_text(header + yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")


_BASE_KEYS = {"name", "type", "enabled", "owner", "schedule", "description", "internal"}
LIVE_TYPE = "mcp"
SETTINGS_COLLECTION = "arlo_categories"
SETTINGS_KEY = "source_settings"


def enabled_overrides(db) -> dict[str, bool]:
    """On/off set on the admin page, by source name ({} without a database or before the first change)."""
    if db is None:
        return {}
    try:
        doc = db.collection(SETTINGS_COLLECTION).get(SETTINGS_KEY) or {}
    except Exception:  # noqa: BLE001 - the file still answers
        return {}
    return {k: bool(v) for k, v in (doc.get("enabled") or {}).items()}


def load_registry(path: Path, db=None) -> Registry:
    """The registry file; with `db`, on/off as set on the admin page (kept in the database) wins."""
    if not path.is_file():
        raise SystemExit(f"Source registry not found: {path}")
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    overrides = enabled_overrides(db)
    sources = []
    for entry in raw.get("sources", []) or []:
        sources.append(
            Source(
                name=entry["name"],
                type=entry["type"],
                enabled=bool(entry.get("enabled", True)),
                owner=entry.get("owner", ""),
                schedule=entry.get("schedule", "weekly"),
                description=entry.get("description", ""),
                internal=bool(entry.get("internal", False)),
                options={k: v for k, v in entry.items() if k not in _BASE_KEYS},
            )
        )
    for source in sources:
        source.enabled = overrides.get(source.name, source.enabled)
    names = [s.name for s in sources]
    duplicates = {n for n in names if names.count(n) > 1}
    if duplicates:
        raise SystemExit(f"Duplicate source names in {path}: {', '.join(sorted(duplicates))}")
    categories = {}
    for name, spec in (raw.get("categories") or {}).items():
        spec = spec or {}
        categories[name] = Category(
            name=name,
            strategy=spec.get("strategy", "FullGraphRAG"),
            entity_types=spec.get("entity_types", "docs"),
            description=spec.get("description", ""),
            label=spec.get("label", ""),
        )
    presets = {k: [str(t).upper() for t in v] for k, v in (raw.get("entity_type_presets") or {}).items()}
    products = {
        key: Product(key=key, name=str((spec or {}).get("name") or key),
                     current=str((spec or {}).get("current") or "auto").strip(),
                     version_order=str((spec or {}).get("version_order") or "numeric_sequential").strip(),
                     versions=[str(v) for v in (spec or {}).get("versions") or []])
        for key, spec in (raw.get("products") or {}).items()
    }
    return Registry(path=path, sources=sources, categories=categories, entity_presets=presets, raw=raw,
                    products=products)
