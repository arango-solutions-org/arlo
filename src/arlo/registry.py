"""
The source registry: the list of approved sources (Part 1.3).

Only sources listed here are synced. Each has an owner and a schedule; the
schedule is informational (cron or a Kubernetes CronJob runs `arlo sync`).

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


@dataclass
class Registry:
    path: Path
    sources: list[Source]
    categories: dict[str, Category]
    entity_presets: dict[str, list[str]]
    raw: dict

    def get(self, name: str) -> Source:
        for source in self.sources:
            if source.name == name:
                return source
        raise KeyError(f"No source named {name!r} in {self.path}")

    def enabled(self) -> list[Source]:
        return [s for s in self.sources if s.enabled]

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
    def set_enabled(self, name: str, enabled: bool) -> None:
        self.get(name).enabled = enabled
        self.save()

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


def load_registry(path: Path) -> Registry:
    if not path.is_file():
        raise SystemExit(f"Source registry not found: {path}")
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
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
        )
    presets = {k: [str(t).upper() for t in v] for k, v in (raw.get("entity_type_presets") or {}).items()}
    return Registry(path=path, sources=sources, categories=categories, entity_presets=presets, raw=raw)
