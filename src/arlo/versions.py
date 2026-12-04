"""
Version catalogs: each product's release lines in order, so a question's version scope
("previous versions", "future versions", "since 3.10", "between X and Y") becomes the
actual list of release lines.

    catalog = Catalog.build(product, rows)     rows: arlo_versions, one per release
    catalog.lines          ["1.0", ..., "3.12", "4.0", "4.x"]       oldest first
    catalog.current        "3.12"   the setting, or the newest released line
    catalog.previous("3.12")        lines before it
    catalog.future()                lines after the current one (unreleased, the roadmap)
    catalog.since("3.10")           after it, up to and including the current one
    catalog.between("3.11", "4.x")  after the first, up to and including the second

The order comes from the product's `version_order` in config/sources.yaml:
numeric_sequential (3.9 < 3.12), alpha_sequential (by name), or arbitrary (the
product's `versions:` list, then release dates). Nothing here knows about a particular
product: the products, their names and their release history are data.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .documents import version_key
from .registry import Product

ORDERS = ("numeric_sequential", "alpha_sequential", "arbitrary")


@dataclass
class Catalog:
    product: Product
    lines: list[str] = field(default_factory=list)  # oldest first
    released: set[str] = field(default_factory=set)
    current: str = ""

    @classmethod
    def build(cls, product: Product, rows: list[dict], extra_lines: list[str] = ()) -> Catalog:
        """
        rows: {line, release_date, prerelease} per release of this product (arlo_versions);
        extra_lines: lines known only from loaded documentation.
        """
        first_date: dict[str, str] = {}
        released: set[str] = set()
        for r in rows:
            line = str(r.get("line") or r.get("name") or "").strip()
            if not line:
                continue
            date = str(r.get("release_date") or "")
            first_date.setdefault(line, "")
            if date and (not first_date[line] or date < first_date[line]):
                first_date[line] = date
            if date and not r.get("prerelease"):
                released.add(line)
        for line in extra_lines:
            first_date.setdefault(line, "")
        for line in product.versions:  # an arbitrary order may name lines not released yet
            first_date.setdefault(line, "")
        lines = sort_lines(list(first_date), product, first_date)
        catalog = cls(product=product, lines=lines, released=released)
        pinned = product.current.strip()
        if pinned and pinned.lower() != "auto":
            catalog.current = pinned
            if pinned not in catalog.lines:
                catalog.lines = sort_lines(catalog.lines + [pinned], product, first_date)
        else:
            catalog.current = next((line for line in reversed(lines) if line in released), "")
        return catalog

    # ------------------------------------------------------------------ scopes
    def _index(self, line: str) -> int | None:
        return self.lines.index(line) if line in self.lines else None

    def previous(self, line: str) -> list[str]:
        i = self._index(line)
        return self.lines[:i] if i is not None else []

    def future(self) -> list[str]:
        i = self._index(self.current)
        if i is None:
            return [line for line in self.lines if line not in self.released]
        return self.lines[i + 1:]

    def since(self, line: str) -> list[str]:
        return self.between(line, self.current) if self.current else []

    def between(self, low: str, high: str) -> list[str]:
        i, j = self._index(low), self._index(high)
        if i is None or j is None:
            return []
        if i > j:
            i, j = j, i
        return self.lines[i + 1:j + 1]

    def is_future(self, line: str) -> bool:
        return line in self.future()

    def line_of(self, version: str) -> str | None:
        """The release line a version belongs to: "3.12.4" -> "3.12", "4" -> "4.x" when listed."""
        version = version.strip().lstrip("vV")
        if version in self.lines:
            return version
        for line in sorted(self.lines, key=len, reverse=True):
            if version.startswith(line + ".") or version.startswith(line + "-"):
                return line
        major = version.split(".")[0]
        return f"{major}.x" if f"{major}.x" in self.lines else None


def sort_lines(lines: list[str], product: Product, first_date: dict[str, str] | None = None) -> list[str]:
    order = product.version_order if product.version_order in ORDERS else "numeric_sequential"
    first_date = first_date or {}
    if order == "alpha_sequential":
        return sorted(lines, key=lambda v: v.casefold())
    if order == "arbitrary":
        listed = {v: i for i, v in enumerate(product.versions)}
        return sorted(lines, key=lambda v: (0, listed[v], "") if v in listed
                      else (1, 0, first_date.get(v) or "9999") + (v,))
    return sorted(lines, key=version_key)


VERSIONS_QUERY = """
FOR v IN arlo_versions
  FILTER v.product IN @products
  RETURN {product: v.product, line: v.line, name: v.name, release_date: v.release_date, prerelease: v.prerelease}
"""


def load_catalogs(db, products: dict[str, Product], doc_versions: dict[str, list[str]] | None = None) -> dict[str, Catalog]:
    """One catalog per configured product, from arlo_versions (and, per product, doc-only lines)."""
    rows: dict[str, list[dict]] = {key: [] for key in products}
    if products and db.has_collection("arlo_versions"):
        for r in db.aql.execute(VERSIONS_QUERY, bind_vars={"products": list(products)}):
            rows[r["product"]].append(r)
    doc_versions = doc_versions or {}
    return {key: Catalog.build(p, rows[key], doc_versions.get(key, [])) for key, p in products.items()}
