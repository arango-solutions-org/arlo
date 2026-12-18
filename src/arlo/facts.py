"""
Exact facts for questions that are about counting, comparing or dates rather than
about what a page says. Each is one AQL query on the timeline graph; the result is
handed to the LLM with the question (QueryService.prepare), like timeline_facts().

  release_facts     "what was the current version in July 2024?", "what is the latest release?",
                    "when was 3.12.4 released?"
  range_facts       "what changed between 3.11 and 3.12?", "... between 3.10.3 and 3.12.14?"
  capability_facts  "how many capabilities does CDP have?", "which capabilities does ArangoDB have?"
  scope_facts       a version scope from understand.py: "what does 3.12 have that no previous version
                    had?", "what is on the roadmap?", "what changed since 3.10?"
"""
from __future__ import annotations

import re
from datetime import date

from .documents import version_order
from .releases import end_of_period, release_dates, releases_as_of

MONTHS = ["january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
          "november", "december"]
MONTH_RE = re.compile(r"\b(" + "|".join(m[:3] for m in MONTHS) + r")[a-z]*\.?\s+(?:of\s+)?(20\d\d|19\d\d)\b", re.I)
ISO_MONTH_RE = re.compile(r"\b(20\d\d|19\d\d)-(\d\d)(?:-(\d\d))?\b")
YEAR_RE = re.compile(r"\b(?:in|during|by|as of|end of|early|late|mid)\s+(20\d\d|19\d\d)\b", re.I)
NOW_RE = re.compile(r"\b(current|latest|newest|most recent|up[- ]to[- ]date)\b", re.I)
CDP_RE = re.compile(r"\b(CDP|CxDP|data platform|contextual)\b", re.I)
ARANGODB_RE = re.compile(r"\bArango ?DB\b", re.I)
# ArangoDB versions (as in query.VERSION_RE) and CDP versions (v4.3.0).
VERSION_RE = re.compile(r"(?<![\w.-])(?:v(?:ersion)?\s*)?([234])\.(\d{1,2}|x)(?:\.(\d{1,2}))?(?:[-.](\d{1,2}))?\b", re.I)
CAPABILITY_RE = re.compile(r"\bcapabilit|\bhow many (?:features|services)\b|\bwhich features\b|\bfeature set\b", re.I)
RANGE_RE = re.compile(r"\b(between|from|since|changed|changes|difference|differences|compare|compared|upgrade|new in)\b", re.I)


def products_in(question: str) -> list[str]:
    cdp, arangodb = bool(CDP_RE.search(question)), bool(ARANGODB_RE.search(question))
    if cdp and not arangodb:
        return ["cdp"]
    if arangodb and not cdp:
        return ["arangodb"]
    return ["arangodb", "cdp"]


def versions_in(question: str) -> list[str]:
    found = []
    for major, minor, patch, build in VERSION_RE.findall(question):
        name = f"{major}.{minor.lower()}" + (f".{patch}" if patch else "") + (f"-{build}" if patch and build else "")
        if name not in found:
            found.append(name)
    return found


def period_in(question: str) -> tuple[str, str] | None:
    """(label, last day) of a month or year the question names."""
    if m := MONTH_RE.search(question):
        month = next(i for i, name in enumerate(MONTHS, 1) if name.startswith(m.group(1).lower()))
        return f"{MONTHS[month - 1].title()} {m.group(2)}", end_of_period(int(m.group(2)), month)
    if m := ISO_MONTH_RE.search(question):
        if m.group(3):
            return m.group(0), m.group(0)
        return m.group(0), end_of_period(int(m.group(1)), int(m.group(2)))
    if m := YEAR_RE.search(question):
        return m.group(1), end_of_period(int(m.group(1)), None)
    return None


PRODUCT_NAMES = {"arangodb": "ArangoDB", "cdp": "Arango Contextual Data Platform (CDP)"}


# ---------------------------------------------------------------------------- releases
def release_facts(db, question: str, today: str | None = None) -> list[str]:
    period = period_in(question)
    if period:
        label, day = period
    elif NOW_RE.search(question):
        label, day = "today", today or date.today().isoformat()
    else:
        label = day = ""
    facts = []
    if day:
        rows = releases_as_of(db, day)
        for product in products_in(question):
            lines = [r for r in rows if r["product"] == product]
            if not lines:
                facts.append(f"No {PRODUCT_NAMES[product]} release is recorded on or before {day}.")
                continue
            lines.sort(key=lambda r: version_order(r["name"]) or 0, reverse=True)
            newest = lines[0]
            text = (f"Release history: as of {label} ({day}), the newest {PRODUCT_NAMES[product]} release was "
                    f"{newest['name']} (released {newest['release_date']}, release line {newest['line']})")
            others = [f"{r['name']} ({r['release_date']})" for r in lines[1:4]]
            if others:
                text += "; the newest releases of the older lines still listed then: " + ", ".join(others)
            facts.append(text + ".")
    named = [v for v in versions_in(question) if re.fullmatch(r"\d+\.\d+\.\d+(-\d+)?", v)]
    if named:
        product = "cdp" if products_in(question) == ["cdp"] else "arangodb"
        for name, when in release_dates(db, named[:4], product).items():
            facts.append(f"Release date: {PRODUCT_NAMES[product]} {name} was released on {when}.")
    return facts


# ---------------------------------------------------------------------------- version ranges
RANGE_QUERY = """
FOR v IN arlo_versions
  FILTER v.product == @product AND v.order > @low AND v.order <= @high
  FOR f, e IN 1 INBOUND v arlo_feature_events
    LET g = FIRST(FOR g IN 1 INBOUND f arlo_feature_group_members RETURN g.name)
    RETURN {event: e.event, name: f.name, kind: f.kind, version: v.name, order: v.order, group: g, note: e.note}
"""
NOTABLE_KINDS = {"feature", "aql_function", "aql_keyword", "aql_feature", "index_type", "http_api", "tool",
                 "deployment_mode", "storage_engine", "platform_service", "driver"}


def _bounds(low: str, high: str) -> tuple[int, int]:
    """Exclusive lower, inclusive upper bound. A release line covers all its releases: 3.12 -> 3.12.x."""
    def line_end(v: str) -> int:
        return (version_order(v) or 0) + 999_999
    low_n = line_end(low) if re.fullmatch(r"\d+\.(\d+|x)", low) else version_order(low) or 0
    high_n = line_end(high) if re.fullmatch(r"\d+\.(\d+|x)", high) else version_order(high) or 0
    return low_n, high_n


def range_facts(db, question: str, limit: int = 40) -> list[str]:
    versions = versions_in(question)
    if len(versions) < 2 or not RANGE_RE.search(question):
        return []
    product = "cdp" if products_in(question) == ["cdp"] else "arangodb"
    low, high = sorted(versions[:2], key=lambda v: version_order(v) or 0)
    low_n, high_n = _bounds(low, high)
    rows = list(db.aql.execute(RANGE_QUERY, bind_vars={"product": product, "low": low_n, "high": high_n}))
    if not rows:
        return [f"Feature timeline: no recorded changes to {PRODUCT_NAMES[product]} after {low} up to {high}."]
    counts: dict[str, int] = {}
    groups: dict[str, int] = {}
    for r in rows:
        counts[r["event"]] = counts.get(r["event"], 0) + 1
        if r["group"]:
            groups[r["group"]] = groups.get(r["group"], 0) + 1
    seen, notable = set(), []
    for r in sorted(rows, key=lambda r: (r["order"], r["event"] != "removed", r["name"])):
        if r["kind"] in NOTABLE_KINDS and (r["name"], r["event"]) not in seen:
            seen.add((r["name"], r["event"]))
            text = f"{r['event']} in {r['version']}: {r['name']}"
            if r.get("note"):
                text += f" - {r['note'][:140]}"
            notable.append(text)
    facts = [
        f"Feature timeline, {PRODUCT_NAMES[product]} changes after {low} up to and including {high}: "
        + ", ".join(f"{n} {e}" for e, n in sorted(counts.items(), key=lambda x: -x[1]))
        + f" ({len(rows)} recorded changes in total, including startup options and metrics).",
    ]
    if groups:
        top = sorted(groups.items(), key=lambda x: -x[1])[:15]
        facts.append("Capabilities with the most changes in that range: " + ", ".join(f"{g} ({n})" for g, n in top) + ".")
    facts += notable[:limit]
    if len(notable) > limit:
        facts.append(f"... and {len(notable) - limit} more named changes (the list above is in version order).")
    return facts


# ---------------------------------------------------------------------------- capabilities
def capability_facts(db, question: str, limit: int = 120) -> list[str]:
    if not CAPABILITY_RE.search(question):
        return []
    from .groups import capabilities

    facts = []
    for product in products_in(question):
        caps = capabilities(db, product)
        if not caps:
            continue
        current = [c for c in caps if c["current"]]
        names = ", ".join(f"{c['name']}" + (f" (since {c['since']})" if c.get("since") else "") for c in current[:limit])
        facts.append(
            f"Capability graph: {PRODUCT_NAMES[product]} currently has {len(current)} capabilities "
            f"({len(caps) - len(current)} more are no longer current; {sum(c['features'] for c in caps)} named features "
            f"in total). These are Arlo's groups of the features named in the release notes and reference docs, "
            f"not an official count. Current capabilities: {names}"
            + (f", and {len(current) - limit} more." if len(current) > limit else ".")
        )
    return facts


# ---------------------------------------------------------------------------- version markers in the docs
# The docs mark additions and removals where they are described:
#   <small>Introduced in: v3.11.11, v3.12.2</small>   Removed in: v3.12.0   Introduced in: v3.11.14-1
MARKER_RE = re.compile(r"(Introduced|Deprecated|Removed|Changed) in: ([^<\n]+)")
MARKER_VERSION_RE = re.compile(r"v?(\d+\.\d+\.\d+(?:-\d+)?)")
HEADING_RE = re.compile(r"^#{1,6}\s+(.*)")
_marker_index: dict = {"key": None, "rows": []}


def _marker_rows(corpus_dir) -> list[dict]:
    """Every marker of the corpus: {version, event, heading, text, title, file}; cached per manifest version."""
    from pathlib import Path

    manifest = Path(corpus_dir) / "manifest.json"
    key = manifest.stat().st_mtime if manifest.is_file() else None
    if key is None:
        return []
    if _marker_index["key"] == key:
        return _marker_index["rows"]
    rows = []
    for path in Path(corpus_dir).rglob("*.md"):
        text = path.read_text(encoding="utf-8", errors="replace")
        if " in: " not in text:
            continue
        lines = text.splitlines()
        title = HEADING_RE.match(lines[0]).group(1) if lines and HEADING_RE.match(lines[0]) else path.stem
        heading = title
        for i, line in enumerate(lines):
            if (h := HEADING_RE.match(line)) and i > 0:
                heading = h.group(1).strip()
                continue
            m = MARKER_RE.search(line)
            if not m:
                continue
            body = []
            for nxt in lines[i + 1 : i + 12]:
                if HEADING_RE.match(nxt) or MARKER_RE.search(nxt):
                    break
                if nxt.strip():
                    body.append(nxt.strip())
            snippet = re.sub(r"\s+", " ", " ".join(body))[:300]
            for version in MARKER_VERSION_RE.findall(m.group(2)):
                rows.append({"version": version, "event": m.group(1).lower(), "heading": heading,
                             "text": snippet, "title": title, "file": path.name})
    _marker_index.update(key=key, rows=rows)
    return rows


def marker_facts(corpus_dir, question: str, limit: int = 15) -> list[str]:
    """For each release the question names (3.12.14, 3.11.14-1): what the docs say was introduced, removed ... in it."""
    named = [v for v in versions_in(question) if re.fullmatch(r"\d+\.\d+\.\d+(-\d+)?", v)][:2]
    if not named:
        return []
    facts, seen = [], set()
    for version in named:
        found = [r for r in _marker_rows(corpus_dir) if r["version"] == version]
        for r in sorted(found, key=lambda r: (r["event"] != "introduced", r["heading"])):
            if (r["event"], r["heading"], r["text"][:80]) in seen:
                continue  # the same passage in another version's copy of the docs
            seen.add((r["event"], r["heading"], r["text"][:80]))
            facts.append(f"Docs: {r['event']} in v{version}: {r['heading']} ({r['title']}): {r['text']}")
            if len(facts) >= limit:
                return facts
    return facts


# ---------------------------------------------------------------------------- version scopes
NEW_SINCE_QUERY = """
FOR v IN arlo_versions
  FILTER v.product == @product AND v.line == @anchor
  FOR f, e IN 1 INBOUND v arlo_feature_events
    FILTER e.event == 'introduced'
    LET before = FIRST(FOR v2 IN 1 OUTBOUND f arlo_feature_events
                         FILTER v2.product == @product AND v2.line IN @previous LIMIT 1 RETURN 1)
    FILTER before == null
    COLLECT name = f.name, kind = f.kind INTO first = v.name
    RETURN {event: 'introduced', name, kind, version: MIN(first)}
"""
LINES_QUERY = """
FOR v IN arlo_versions
  FILTER v.product == @product AND v.line IN @lines
  FOR f, e IN 1 INBOUND v arlo_feature_events
    RETURN {event: e.event, name: f.name, kind: f.kind, version: v.name, order: v.order, note: e.note}
"""


def _kind_rank(question: str):
    """Kinds the question names first ("functions" -> aql_function), then the notable ones."""
    words = set(re.findall(r"[a-z]+", question.lower()))
    words |= {w[:-1] for w in words if w.endswith("s")}

    def rank(kind: str) -> int:
        parts = set((kind or "").split("_"))
        if parts & words:
            return 0
        return 1 if kind in NOTABLE_KINDS else 2

    return rank


def mentioned_in(text: str):
    """A test "does this earlier documentation mention the item?" (text: lowercase)."""

    def seen(name: str) -> bool:
        name = (name or "").strip().lower()
        if len(name.rstrip("()")) < 3:
            return True  # too short to tell (and usually not a real item)
        if name.endswith("()"):
            return name[:-1] in text  # "random(" for RANDOM()
        if name not in text:  # the quick test first: most items are not there at all
            return False
        return re.search(r"(?<![\w-])" + re.escape(name) + r"(?![\w-])", text) is not None

    return seen


def scope_facts(db, question: str, u, product_name: str, limit: int = 60, seen_before=None) -> list[str]:
    """
    Timeline facts for a version scope (understand.Understanding): what the anchor line
    introduced that no earlier line had (scope "previous"), or the changes recorded for the
    scope's lines (future, since, range, exact). [] when the scope names no lines.
    """
    if not u.product or u.scope == "none":
        return []
    if u.scope in ("exact", "current", "all") and u.intent not in ("changes", "roadmap"):
        return []  # a question about one version's docs ("how do I ... in 3.10?") needs no change list
    rank = _kind_rank(question)
    if u.scope == "previous" and u.anchor:
        rows = list(db.aql.execute(NEW_SINCE_QUERY, bind_vars={
            "product": u.product, "anchor": u.anchor, "previous": u.lines}))
        if seen_before:  # the timeline may lack an item's early history: earlier docs that name it settle it
            rows = [r for r in rows if not seen_before(r["name"])]
        head = (f"Feature timeline, {product_name} {u.anchor} compared with every earlier release line "
                f"({u.lines[0]} to {u.lines[-1]}): " if u.lines else
                f"Feature timeline, {product_name} {u.anchor} (no earlier release lines recorded): ")
        if not rows:
            return [head + "nothing recorded as introduced in it that no earlier line had."]
        counts: dict[str, int] = {}
        for r in rows:
            counts[r["kind"]] = counts.get(r["kind"], 0) + 1
        rows.sort(key=lambda r: (rank(r["kind"]), r["kind"] or "", r["name"]))
        facts = [head + f"{len(rows)} items introduced in {u.anchor} that no earlier line has (no timeline record, "
                 + ("not named in earlier documentation" if seen_before else "") + "; "
                 + ", ".join(f"{n} {k}" for k, n in sorted(counts.items(), key=lambda x: -x[1])) + ")."]
        facts += [f"new in {r['version']} ({r['kind']}): {r['name']}" for r in rows[:limit]]
        if len(rows) > limit:
            facts.append(f"... and {len(rows) - limit} more.")
        return facts
    if not u.lines:
        return []
    rows = list(db.aql.execute(LINES_QUERY, bind_vars={"product": u.product, "lines": u.lines}))
    label = {"future": "unreleased (planned) lines", "since": f"lines after {u.anchor} up to the current release",
             "range": f"lines after {u.anchor} up to and including {u.end}"}.get(u.scope, "line(s)")
    head = f"Feature timeline, {product_name} {label} ({', '.join(u.lines)}): "
    if not rows:
        return [head + "no recorded changes."]
    counts = {}
    for r in rows:
        counts[r["event"]] = counts.get(r["event"], 0) + 1
    seen, notable = set(), []
    for r in sorted(rows, key=lambda r: (rank(r["kind"]), r["order"] or 0, r["name"])):
        if (r["name"], r["event"]) not in seen and rank(r["kind"]) < 2:
            seen.add((r["name"], r["event"]))
            text = f"{r['event']} in {r['version']}: {r['name']}"
            if r.get("note"):
                text += f" - {r['note'][:140]}"
            notable.append(text)
    facts = [head + ", ".join(f"{n} {e}" for e, n in sorted(counts.items(), key=lambda x: -x[1]))
             + f" ({len(rows)} recorded changes)."]
    facts += notable[:limit]
    return facts


# ---------------------------------------------------------------------------- facts-only pages
VERSION_TOPIC_RE = re.compile(
    r"\b(versions?|releases?|released|current|latest|newest|stable|deprecated|supported|support|lts|end[- ]of[- ]life|"
    r"eol|upgrade|roadmap|in development|\d+\.\d+)\b", re.I)


def facts_only_pages(corpus_dir) -> list[tuple[dict, str]]:
    """The corpus pages kept out of AutoGraph to be given as facts: [(metadata, text)]."""
    import json
    from pathlib import Path

    from .documents import facts_only

    root = Path(corpus_dir)
    try:
        documents = json.loads((root / "manifest.json").read_text(encoding="utf-8"))["documents"]
    except (OSError, ValueError, KeyError):
        return []
    pages = []
    for meta in documents.values():
        path = root / meta.get("source", "") / meta.get("file_name", "")
        if facts_only(meta) and path.is_file():
            pages.append((meta, path.read_text(encoding="utf-8")))
    return pages


def versions_page_facts(corpus_dir, question: str) -> list[str]:
    """For a question about versions or releases: the generated versions page (each product's versions, status, current release)."""
    if not VERSION_TOPIC_RE.search(question):
        return []
    facts = []
    for meta, text in facts_only_pages(corpus_dir):
        body = re.sub(r"^# .*\n+", "", text).strip()
        facts.append(f"{meta.get('title', 'Page')} (from {meta.get('url') or 'the docs'}):\n{body}")
    return facts
